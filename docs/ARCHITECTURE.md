# OM 项目架构（现状基线与 R2.3 目标设计）

> **全项目唯一项目架构权威文档**：本文是 `options-monitor`（OM）唯一的系统架构正文，按主题就地说明**当前已实现基线**、**R2.3 目标架构设计**与**现状差距/演进收口**。后续各阶段落地后直接在本文对应章节就地更新并收掉差距，演进历史通过 Git 追溯；仓库不另维护第二份目标架构文档。
>
> - **当前代码基线**：全文系统核查基于 `VERSION = 4.6.130`、源仓库 `main@13a2ad23c6a089df4f41492d906f82526d4bd35b`（PR #1695，已完成 WU-2/WU-3/WU-4 端口与 `src/adapters/` 收拢）；入库前已增量核对 `main@dcb5a546f`（含 #1696 CI xdist、#1697 Wheel 无效 Delta 证据全市场按 `unavailable` 处理及复用冻结 `required_data` 财报目录、#1698 普通开仓可靠财报覆盖与单腿宽价差提醒保留、#1699 OpenD 升级文档补充），与本文架构边界一致（源码已合入 `main` 不代表线上生产已更新）
> - **目标设计版本**：架构设计 **R2.3**，承接已定稿的 **R2.2 业务模块职责清单**（9 个业务组 42 项职责 + 3 项共用支撑 `S1–S3`，2027-01-01 复审定稿）。**R2.2 的 42 项职责是业务边界切分，不代表 42 个插件或代码包**；其中 S3 在 R2.3 中正式收口为**外部 Agent 经原生 `./om` CLI 操作 OM，内部 Bot 不进入目标架构**
> - **现状与目标严格区隔**：本文凡标明“目标设计 / 交接待理顺 / 待实施 / 预留能力 / 接口示意”的内容均尚未在当前源码中完整落地，**不得视为现行可用 API、已删遗留路径或线上已启用状态**。本架构设计不改动现行财报、汇率、资金与持股额度、止盈移仓、Wheel 生命周期、出金预扣、指派扣款预留及本地期权账本等已确认交易合同
> - **专题文档分工**：产品域与用户任务见 [PRODUCT_ARCHITECTURE.md](PRODUCT_ARCHITECTURE.md)；开仓策略口径与 Combo 退役细则见 [STRATEGY_ARCHITECTURE.md](STRATEGY_ARCHITECTURE.md)；期权账本事件与投影契约见 [LEDGER_ARCHITECTURE.md](LEDGER_ARCHITECTURE.md)；Bot 历史档案见 [BOT_DESIGN.md](BOT_DESIGN.md)。上述专题文档均以本文作为项目级架构分层、模块归属与统一调用规范的唯一权威来源，不再平行定义第二套项目架构

## 目录

- [1. 总体架构方向、代码分层与硬性规则](#1-总体架构方向代码分层与硬性规则)
- [2. OM 最小内核边界](#2-om-最小内核边界)
- [3. 外部入口、原生 CLI、入站通道与 Bot 遗留演进](#3-外部入口原生-cli入站通道与-bot-遗留演进)
- [4. 内置插件、端口适配与 R2.2 业务职责映射](#4-内置插件端口适配与-r22-业务职责映射)
  - [Optional Capabilities and Providers](#optional-capabilities-and-providers)
  - [4.2 内置插件规划与独立业务模块边界](#42-内置插件规划与独立业务模块边界)
  - [4.3 R2.2 业务职责清单归属与现状映射](#43-r22-业务职责清单归属与现状映射)
- [5. 统一调用约定、接口契约与依赖方向约束](#5-统一调用约定接口契约与依赖方向约束)
- [6. 核心运行链路、三大业务流程与失败隔离](#6-核心运行链路三大业务流程与失败隔离)
- [7. 配置、运行时状态与代码改动指引](#7-配置运行时状态与代码改动指引)
- [8. 分阶段演进路线、未决项与验收标准](#8-分阶段演进路线未决项与验收标准)
- [9. 关联专题与权威文档](#9-关联专题与权威文档)

---

## 1. 总体架构方向、代码分层与硬性规则

`options-monitor` 是一个对操作副作用敏感的本地单体应用，保持**单体部署、进程内调用**，不引入微服务、RPC 或通用消息总线。在 R2.2 业务职责边界基础上，R2.3 确立三项长期架构方向：

1. **小内核、独立业务模块、选择性插件化**：内核只守护不可绕过的系统约束与共享受保护状态；核心计算与业务规则按独立职责封装；可替换的数据源、策略组、风险分析与通知渠道采用内置插件化接口。
2. **外部 Agent 经原生 CLI 操作 OM，逐步退役内部 Bot**：由外部 Agent（如 Cindy）承担目标理解、能力组合、二次确认与结果解释；OM 聚焦确定性业务能力与结构化 CLI 契约，不再维护内置智能对话助手定位。
3. **统一调用契约，不设中央调度中转站**：模块通过类型化公开接口直接调用，跨模块多阶段流程由应用编排层组织，受保护状态变更集中由内核权威接口守卫。

### 1.1 目标总体分层

```mermaid
flowchart TB
  U["用户"] --> A["外部 Agent"]
  U -->|直接操作| CLI
  A --> CLI
  T["定时任务"] --> CLI

  subgraph OM["OM 系统（单体进程内）"]
    CLI["原生 CLI（./om）"] --> APP["应用编排层"]
    APP --> M["独立业务模块"]
    APP --> P["内置插件"]
    APP --> K["OM 内核"]
    P -->|公开接口| M
    M --> K
    P --> K
  end

  P --> EXT["券商 · 行情 · 新闻 · 通知渠道"]
```

箭头表示允许的依赖与调用方向。一次业务请求只调用完成目标所必需的能力，不经由万能中央转发层。

| 架构层级 | 核心职责 | 明确不负责 |
|---|---|---|
| 外部 Agent | 理解用户目标、组合原生 CLI 能力、承担二次确认与结果解释 | 不绕过 CLI 写本地账本/配置，不替 OM 虚构业务结论 |
| 原生 CLI（`./om`） | 能力发现（`--schema`）、参数解析、全局隔离参数、结构化 JSON/文本输出 | 不持有策略计算、额度分配、账本投影或业务校验规则 |
| 应用编排层 | 组织确定性跨模块多阶段流程、并发/超时边界、失败隔离与数据传递 | 不自行定义筛选、分配、止盈或告警业务规则 |
| 独立业务模块 | 独立完成特定业务域计算与判断，接收带来源输入并执行自身业务校验 | 不反向调用 CLI，不跨模块直写其他模块数据表 |
| 内置插件 | 提供可替换、可独立启停的外部集成、策略、风险分析与通知渠道能力 | 不直接导入其他插件实现，不绕过内核修改账本或额度 |
| OM 内核 | 维护不可绕过的系统约束与共享受保护状态（身份、准入、账本事务、额度、封存快照、运行上下文） | 不做策略判断、不选合约、不作所有业务模块的中央流程调度器 |

### 1.2 现状基线与 R2.3 目标总对照

| 维度 | 当前实现基线（`v4.6.130` / `main@13a2ad23c`） | R2.3 目标架构与差距收口 |
|---|---|---|
| 外部调用入口 | 统一原生 `./om` CLI（`--version` / `--schema` / `--json`）；旧外部 Tool Gateway（`./om tools`、`./om-agent`）已退役 | 保持原生 `./om` CLI 与外部确认模型（`approval_model: "external"`），不发明新外部协议 |
| 内部 Bot 状态 | 旧自研 LLM Harness（`om bot run` / `eval` / `migrate`、`om_chat` Scene）已退役；但 `src/application/bot/control/` 仍支撑确定性斜杠控制、飞书/微信入站、指派卡片权限校验、成交在途归属恢复与配置编译 | 彻底取消内置智能助手定位；先将权限校验、在途恢复与业务查询迁回内核与业务模块，并核实生产入站/卡片实际使用，再退役私有注册表、通用执行器与无消费者 Bot 代码（见 [第 3 节](#3-外部入口原生-cli入站通道与-bot-遗留演进)） |
| CLI 与 `agent_tools` 耦合 | `operator_ops.py`、`observability_ops.py` 等多个 CLI 处理器仍直接调用 `tool_execution.execute_tool()` 或 `src/application/agent_tools/*` | 原生 CLI 直接调用对应应用编排与业务服务，不再经由 Bot 私有工具执行器或重复适配层中转 |
| 端口与适配器布局 | 已完成 WU-2/3/4：纯标准库叶端口位于 `src/ports/`，厂商/集成/渠道适配器集中于 `src/adapters/`，准入位于 `src/application/provider_admission.py` 与 `src/application/plugin_runtime.py` | 沿用现有 `src/ports/`、`src/adapters/` 与准入基础，继续将策略与风险分析收拢至清晰公开接口与注入边界 |
| 内置插件目录 | `PLUGIN_CATALOG`（schema 3）固定 7 项内置能力：`market-opend`、`broker-futu`、`broker-longbridge`、`pm`、`position-advice`、`feishu`、`wechat` | 保持单体内置按需加载形态；在现有 7 项基础上按领域收拢财报/宏观日历、普通开仓、Wheel 选约、持仓建议（已内置）、风险分析与通知渠道；预留能力（A2b/A4/D3/F4a/F4b）**当前均未落地** |
| 开仓策略与容量边界 | 活跃开仓仅 CSP、CC、Wheel；Combo Yield 开仓与事后配对写入已退役（仅保留历史只读与结案兼容）；新开仓上限只依赖 C2a；`#1694` 已闭环 Wheel Put 原轮普通 CSP 请求封存与复验交接（`wheel_candidate_snapshot.v3` 显式封存并校验 `ordinary_put_claims`，旧快照缺证据明确拒绝，Call-only 快照保持兼容） | 普通开仓（CSP/CC）与 Wheel 选约并列并通过内核统一额度分配协作（见 [第 6.2 节](#62-流程一普通开仓与-wheel-选约)） |
| 持仓建议与基础告警 | `position-advice` 已内置于 `domain/domain/position_advice/`（含止盈、Put 下移、Call 上滚）；核心持仓风险告警实现位于 `domain/domain/position_risk_alerts.py`，独立于 `position-advice` 插件 | 固化同一边界：止盈与移仓同属 `position-advice` 插件但独立判定与输出；C2b 仅用于 G3 中的 CC 上滚；关闭插件时 G1 基础告警继续独立运行（见 [第 6.3 节](#63-流程二持仓建议与基础风险告警)） |

### 1.3 物理代码分层、静态规则与导出契约

| 代码层 | 目录 | 现行职责归属 |
|---|---|---|
| Interfaces | `src/interfaces/` | 原生 CLI（`./om`）、质量 CLI 与 Inbound Control 请求/响应适配 |
| Application | `src/application/` | 应用编排、配置构建、扫描流水线、通知交付、统一提供方准入（`provider_admission.py`）、内置能力注册表（`plugin_runtime.py`）与离线券商身份（`broker_identity.py`） |
| Ports | `src/ports/` | 纯叶标准库提供方 `Protocol` 契约、中性 DTO 与统一 `PortError` 体系（零内部模块与零第三方 SDK 依赖） |
| Adapters | `src/adapters/` | 收拢后的外部适配器：`src/adapters/futu/`（含独立内置入口 `market_opend` 与 `broker_futu`）、`src/adapters/longbridge/`（与 `futu` 严格双边零交叉导入）、`src/adapters/{feishu,wechat,pm}/`（惰性加载传输层） |
| Domain | `domain/domain/` | 确定性策略、持仓建议（`domain/domain/position_advice/`）、基础持仓风险告警（`position_risk_alerts.py`）、调度、通知、账本投影、容量与 schema 规则 |
| Infrastructure | `src/infrastructure/` | 中性底层设施：`fetch_control`、`tabular_records`、`external_services`、`signed_cursor`、`http_json`、`exchange_rates`、`secret_store`、本地 SQLite 存储、`feishu_bitable` 与薄传输兼容辅助 |
| Storage | `domain/storage/` | 本地目录路径约定与面向运行状态/报告的仓储读写 |

**不可绕过的代码分层与导入规则（现行静态门禁已生效）：**

- `domain/domain` 禁止导入 `src` 或 `scripts`。
- `src/application` 禁止导入 `scripts`。
- `src/ports` 必须保持纯叶模块：仅允许 Python 标准库导入，禁止出现厂商专有标识。
- 核心代码对 `src/adapters/*` 的导入仅允许经 `src/application/provider_admission.py` 进入（`src/application/opend_upgrade_receipt.py` 仅限于 `market-opend`）；`feishu`、`wechat`、`pm` 仅经 `src/application/channels/plugins.py` 与 `src/application/plugin_runtime.py` 惰性加载。`src/adapters/` 之外的核心代码禁止导入厂商 SDK（`futu`、`longbridge`、`lark_oapi`），唯一例外为 `plugin_runtime.py::validate_longbridge_sdk` 与 `plugin_runtime.py::validate_feishu_sdk`。`src/adapters/futu/` 与 `src/adapters/longbridge/` 保持严格双边零交叉导入隔离。
- `scripts/` 仅保留运维包装、发布辅助、诊断与一次性脚本，委托 `src` 或 `domain` 实现。
- 对外行为统一经原生 `./om`（`--version`、`--schema`、`--json`，见根目录 [SKILL.md](../SKILL.md)）或文档声明的 `python -m src.application...` 入口进入。
- **Python 导出契约与静态门禁**：凡定义 `__all__` 的模块仅能列出本模块绑定的字面名称（由 Ruff 规则 `F822` 全仓强制）。当前决策公开门面归属 `src.application.ledger.current_decision_projection`（固定 44 项导出集合，按对象身份绑定各子域 owner）；`src.application.ledger.current_decision_runtime` 导出 15 项运行时与兼容名称；`src.application.agent_tools.diagnostics` 导出 4 项现行诊断工具名（不保留已退役工具的未绑定别名）。契约核验命令：

```bash
./.venv/bin/python -m pytest -q tests/test_ledger_module_facades.py tests/test_agent_plugin_contract.py
./.venv/bin/python -c 'exec("from src.application.agent_tools.diagnostics import *"); exec("from src.application.ledger.current_decision_runtime import *"); exec("from src.application.ledger.current_decision_projection import *")'
./.venv/bin/python -m ruff check .
```

### 1.4 五项架构概念的严格区分

为防止后续改造中职责混写，系统明确区分以下五类机制：

1. **应用编排（Application Orchestration）**：由应用服务组织多模块顺序执行（如开仓轮次、持仓评估、成交入账），传递本轮冻结证据与运行上下文，仅负责流程衔接与失败隔离。
2. **公开接口（Public Interfaces）**：模块之间通过稳定、类型化的公开接口（Python `Protocol` 或公开门面）协作，禁止越界导入内部实现细节。
3. **注入适配器（Injected Adapters）**：可替换插件（行情、券商、新闻、渠道等）的注册与准入经内核完成，但业务执行期通过启动或请求装配注入的标准接口直接调用，不经中央字符串分发器转发。
4. **业务自身校验（Module Self-Validation）**：每个业务模块必须自行校验输入完整性、来源资格、时效与领域前置条件（如标的一致性、乘数合法性、证据完整度），不得依赖上游调用方或编排层替其兜底。
5. **授权与写入保护（Authorization & Protected State）**：发送人/账户身份核验、写操作授权、版本冲突校验（CAS / source SHA / optimistic lock）、原子事务与幂等保护属于内核与权威写接口的不可绕过防线；交互式二次确认策略按 `approval_model: "external"` 归外部调用方。

---

## 2. OM 最小内核边界

内核收敛为**不可绕过的系统约束与共享受保护状态管理**，不承担策略判断或通用业务编排。

```mermaid
flowchart TB
  K["OM 内核"] --> A["身份与权限"]
  K --> B["配置与插件运行"]
  K --> C["账本与事务"]
  K --> D["担保与额度"]
  K --> E["决策快照与审计"]
  K --> F["运行上下文"]
```

| 内核能力 | 负责范围 | 基线现行位置（`13a2ad23c`） | 目标差距与收口方向 |
|---|---|---|---|
| 身份与权限 | 逻辑/物理账户身份、券商绑定、操作授权、作用范围与跨户隔离 | `src/application/account_config.py`、`src/application/broker_identity.py`、`src/application/bot/control/policy.py` | 卡片回调与写操作权限校验须从 `bot.control.policy` 迁入独立内核权限边界 |
| 配置与插件运行 | 配置解析/新鲜度、端口注册、内置能力准入与可选 SDK 校验 | `src/ports/`、`src/application/config_yaml.py`、`src/application/provider_admission.py`、`src/application/plugin_runtime.py` | 解除 `config_yaml.py` 对 Bot 模型配置编译的强耦合 |
| 账本与事务 | 成交事实、归属、原子事务、乐观锁/CAS、幂等与投影一致 | `src/application/ledger/api.py`、`domain/domain/ledger/` | 保持 `ledger.api` 唯一入口；将在途成交归属恢复从 `bot.control` 迁回账本/操作存储边界 |
| 担保与额度 | 出金预扣、指派待扣预留、三桶互斥、锁股、可用量与跨策略同轮资源仲裁 | `domain/domain/risk_capacity.py`、`domain/domain/cash_occupancy.py`、`domain/domain/wheel_call_allocation.py`、`src/application/withdrawal_reserve.py`、`src/application/assignment_cash_reserve.py`、`src/application/ledger/wheel_capacity.py` | 补齐 Wheel Put 登记复验的原普通 CSP 请求快照交接（见 [第 6.2 节](#62-流程一普通开仓与-wheel-选约)） |
| 决策快照与审计 | 决策版本、封存摘要、输入/证据溯源、历史留存与审计记录 | `src/application/opening_candidate_snapshot.py`、`src/application/wheel/candidate_snapshot.py`、`src/application/candidate_snapshot_manifest.py`、`src/infrastructure/decision_history_sqlite.py` | 统一跨策略封存交接契约，确保历史复盘与 Wheel Put 复验均不丢失原轮证据 |
| 运行上下文 | 统一时钟、轮次标识（`run_id`）、追踪、取消与超时预算（`deadline`） | `src/application/tick_run_context.py`、`src/infrastructure/fetch_control.py`、`src/application/read_execution.py` | 逐步收口为轻量不可变 `RunContext` 契约，不把全量账户/数据库塞入全局上下文 |

**内核明确不负责以下事项：**

- 选哪张期权合约；
- 选择哪种波动率口径；
- 判定是否触发止盈或移仓；
- 判断是否存在异常新闻或解释个股异动；
- 决定哪些简报条目应该推送；
- **承担所有业务模块的下一步流程调度（禁止将内核退化为中央总线/调度器）**。

---

## 3. 外部入口、原生 CLI、入站通道与 Bot 遗留演进

### 3.1 原生 `./om` CLI 与内部工具耦合

**当前已实现（基线 `13a2ad23c`）：**

- `./om` 是人工、外部 Agent 与脚本的单一对外 CLI（支持离线 `--version`、`--schema`、`./om <cmd> --schema` 与 `--json`，规范见根目录 [SKILL.md](../SKILL.md)）。
- 所有命令经 `src.interfaces.cli.main` 路由，单一声明式命令规范位于 `src.interfaces.cli.specs`，由 `src.interfaces.cli.command_spec` 编译并由 `src.interfaces.cli.registry` 惰性索引（`src.interfaces.cli.schema_registry` 保持公开兼容门面）。期权持仓 CLI 按职责拆分在 `src.interfaces.cli.option_positions` 之下（`option_positions_query.py`、`option_positions_write.py`、`option_positions_lifecycle.py`、`option_positions_maintenance.py`）。
- 外部 CLI Tool Gateway（`./om tools`、`./om-agent` 及已移除的 `src.interfaces.agent` 包）与旧 `src.application.agent_tool_handlers` 分发器均已退役。
- **现行耦合差距**：`src/application/tool_execution.py`、`src/application/agent_tool_registry.py`（收集器/元数据适配器，各领域 `TOOLS` 定义在 `src/application/agent_tools/` 下）与 `src/application/agent_tools/*` 仍作为内部模块被确定性 Control 及多个原生 CLI 处理器复用（例如 `src/interfaces/cli/operator_ops.py` 的 `position-advice` 与 `src/interfaces/cli/observability_ops.py` 的 `status`）。

以主动查询移仓建议（`./om position-advice roll-down`）为例，现状与 R2.3 目标对比如下：

**当前实现调用链（基线 `13a2ad23c`）**

```mermaid
flowchart TB
  A1["外部 Agent"] --> B1["OM CLI（operator_ops.py）"]
  B1 --> C1["Bot 私有工具执行器（tool_execution.py）"]
  C1 --> D1["Agent 工具注册表（agent_tool_registry.py）"]
  D1 --> E1["Agent 工具适配代码（agent_tools/*）"]
  E1 --> F1["移仓业务服务（short_put_roll.py）"]
  F1 --> G1["持仓建议插件（domain/domain/position_advice）"]
```

**R2.3 目标调用链（阶段二收口目标）**

```mermaid
flowchart TB
  A2["外部 Agent"] --> B2["OM CLI"]
  B2 --> C2["持仓应用编排 / 移仓业务服务"]
  C2 --> D2["持仓建议插件"]
```

### 3.2 入站消息、通知投递与 Bot 遗留分类处置

**当前已实现（基线 `13a2ad23c`）：**

- `./om bot ...`（兼容别名 `om agent` / `om assistant`）公开 `--schema` 动作仅含 `timeline`、`configure`、`model add`、`model use`，另保留隐藏运维动作（`handle`、`commands`、`capabilities`、`llm-check`、`model catalog|list|current|check`、`pending list`、`audit recent`、`upgrade-worker`、`runs`、`cancel`、`events`、`replies`）。
- 旧进程内自研 LLM Agent 循环（`./om bot run`、`./om bot eval`、`./om bot migrate`、`om_chat` Scene、`request_control_preview` 与已移除的 `bot/{local_harness,host,service,scene,memory,memory_worker,tools,tool_discovery,event_store,session,result_admission,migration}.py`）均已退役。
- 现行远端入站消息将渠道传输与确定性控制分离：

```text
Feishu / WeChat 内置渠道传输（src/adapters/{feishu,wechat}/）
-> src.application.channels.ChannelService
-> src.application.inbound.feishu(_ws) / src.application.channels.wechat_clawbot.inbound
-> src.application.bot.control.runtime.handle_bot_turn
-> src.application.bot.control.inbound_service.handle_bot_request
   (1) 已鉴权分析任务取消/替换（若存在活跃分析）
   (2) 可选 Linux Mode B 私聊 `/prompt`（src/application/analysis/，无写/确认/应用权限）
   (3) 显式确定性斜杠命令或同范围待办确认/取消（如 `确认升级`）-> deterministic Control
   (4) 其余未知私聊返回固定帮助文案（UNKNOWN_PRIVATE_HELP_TEXT），非私聊静默忽略（无隐式 LLM 聊天）
-> 审计 / pending operation / reply outbox 持久化
-> 渠道回复
```

- **渠道与通知投递边界**：`src.application.channels` 统一管理渠道能力注册与分发，入站控制与出站通知共享 `ChannelAdapter`；`src.application.inbound` 保持薄适配；`src.application.channels.plugins` 惰性加载 `src/adapters/feishu/` 与 `src/adapters/wechat/`（飞书长连接入站按需加载可选 `lark-oapi`），核心保留纯载荷构造、渲染、历史校验、权限与持久化（Feishu Bitable 不依赖消息适配器）。`notification_delivery_route.resolve_notification_delivery_routes` 选定账户绑定目标；`notification_fanout` 在适配器之上冻结目标身份、正文与独立子义务，业务 owner 投影 `partial/confirmed/unknown` 聚合态，纯投递重试跳过已确认/已受理/未知子项且不重复账本或业务副作用，不跨平台自动回退（历史单目标记录仍可读）。`bot.models` 与 `bot.active_model` 在 `config.yaml` 及 `resolved/config.bot.json` 中保留配置兼容，旧在线模型探测与进程内对话已禁用。

**重要事实：Bot 命名空间尚未从源码删除，以下 7 类依赖在基线 `13a2ad23c` 中均仍可达：**

| 现行依赖位置 | 当前实际行为 | R2.3 处理方向 |
|---|---|---|
| `src/interfaces/cli/operator_ops.py:135-165` | `position-advice read` 调用 `src/application/agent_tools/position_advice_read_impl.py:76`（进而调用简报查询）；`evaluate` / `roll-down` / `roll-up` 调用 `execute_tool()` | 迁至独立业务查询/编排服务，CLI 直调业务接口 |
| `src/interfaces/cli/observability_ops.py:23` 及多个 CLI 处理器 | `om status` 调用 `execute_tool("runtime_status", ...)`；`receipts`、`candidates`、`daily-brief`、`option-positions`、`config`、`symbols`、`withdrawals` 等直接导入 `src/application/agent_tools/*` | 将有效查询与业务封装迁回各自领域应用服务，拆除重复适配层 |
| `src/application/tool_execution.py:10-41` | 文件说明仍将其定义为 Bot 私有执行适配器，承担注册表查找、写入门禁与统一响应包装 | 解除 CLI 依赖后，与 `src/application/agent_tool_registry.py` 一并退役 |
| `src/application/trades/auto_intake.py:2858` | 成交监听循环调用 `src/application/bot/control/attribution_operations.py::recover_attribution_operations` 与 `InboundOperationStore` 执行在途归属操作恢复 | 将在途操作恢复与核验能力迁入成交/账本或内核操作存储边界，解除对 `bot.control` 依赖 |
| `src/application/assignment_cash_notification.py:2135` | 指派扣款卡片回调调用 `src/application/bot/control/` 中的 `enforce_trade_write_allowed` 与 `check_sender_allowed` | 保留卡片交互时，将发送人/管理员写权限校验迁入内核身份与权限边界 |
| `src/application/inbound/feishu.py:157`、`src/application/channels/wechat_clawbot/inbound.py:300` | 飞书与微信入站适配器将消息送入 `handle_bot_turn()` | 区分通知交付、授权卡片回调与入站聊天命令；入站命令去留须核实生产环境实际使用后再决策 |
| `src/application/config_yaml.py:19` | YAML 配置编译器导入 `src/application/bot/control/llm_model_profiles.py::resolve_authoring_bot_config` | 随 Bot 模型配置退役评估一并解耦，避免核心配置编译强耦合 Bot 子域 |

**Bot 遗留三类处置清单（R2.3 目标）：**

| 分类 | 具体能力 | 处置规则 |
|---|---|---|
| **必须保留并迁出** | 业务查询（候选、持仓建议、决策历史、配置校验、运行记录、出金订正）、权限与写入保护（身份核验、操作授权、版本冲突校验、幂等保护）、成交在途归属操作恢复、既有结构化 JSON 回执契约 | 先迁回内核或各自业务模块并保留兼容契约，解除对 `bot` 命名空间依赖 |
| **逐步退役** | OM 内部自然语言助手定位与模型配置、Bot 私有工具注册表（`agent_tool_registry.py`）、通用工具执行器（`tool_execution.py`）、重复的 `agent_tools/*` 适配层、旧 Bot 会话上下文管理、已无消费者的兼容命令与配置 | 必须在全部有效能力迁出、历史操作与数据完成承接核对后分阶段退役 |
| **核实生产使用后再决策** | 飞书/微信纯聊天与斜杠命令入站、指派待扣等业务通知卡片回调、历史审计与操作存储（`inbound_control.sqlite3` / `BotHostStore`）的兼容保留期限 | **不得仅凭静态依赖推断生产是否启用**；退役或保留须以目标主机有效配置、服务状态与运行回执为依据 |

**目标形态：通知投递、授权卡片回调与外部 Agent/CLI 解耦**

```mermaid
flowchart TB
  A["外部 Agent（如 Cindy）"] --> B["原生 OM CLI（./om）"]
  B --> C["OM 应用编排与业务能力"]
  C --> D["通知交付模块"]
  D --> E["飞书渠道插件"]
  D --> F["微信渠道插件"]
  E -->|授权卡片回调| G["受保护业务操作接口"]
  G --> C
```

---

## 4. 内置插件、端口适配与 R2.2 业务职责映射

### Optional Capabilities and Providers

OM 将策略、账本、证据资格与风险计算留在核心；外部能力通过 `src/ports/` 纯叶协议、统一业务准入 `src/application/provider_admission.py`、离线身份投影 `src/application/broker_identity.py` 与 PM 边界进入：

```mermaid
flowchart LR
  OM["OM application"] --> Ports["src/ports protocols"]
  OM --> PA["src/application/provider_admission.py"]
  OM --> BI["src/application/broker_identity.py"]
  OM --> PM["portfolio_management"]
  PA --> Ports
  PA --> OpenD["OpenD market data"]
  PA --> Futu["Futu holdings, cash and trades"]
  PA --> LB["Longbridge holdings and cash"]
  PM --> PKG["built-in src.adapters.pm"]
  PKG --> HTTP["PM HTTP service"]
```

- **现行 7 项内置能力（`src/application/plugin_runtime.py::PLUGIN_CATALOG`，schema 3）**：`market-opend`（`src/adapters/futu/market_opend`）、`broker-futu`（`src/adapters/futu/broker_futu`）、`broker-longbridge`（`src/adapters/longbridge`）、`pm`（`src/adapters/pm`）、`position-advice`（`domain/domain/position_advice`）、`feishu`（`src/adapters/feishu`）、`wechat`（`src/adapters/wechat`）。原外部插件 wheel 发布、`om-plugins.json`、`om plugins install/uninstall` 与自定义 `sys.meta_path` 查找器均已退役。
- **行情提供方边界**：由 `market_data.provider` 选择（现行内置 `market-opend` / `opend`）。required-data 规划、预热、普通扫描与交互候选查询解析同一能力 owner；选择行情提供方**不授予**券商账户访问权。所选来源身份绑定 required-data 计划、缓存元数据、冻结消费者与报价回执，切换提供方即失效旧数据；非 OpenD 状态快照使用规范 `market_data` 能力并保留真实 `payload.source`。Tick 就绪探测仅在选中时检查 OpenD 行情，并独立检查每个已启用的富途券商绑定；手机验证门禁仅拦截依赖相应能力的运行。
- **券商资产与长桥边界**：由 `account_settings.<account>.type`（YAML 中 `accounts.<account>.type`）声明，`portfolio.source: auto` 按账户选择 `futu` 或 `longbridge`，显式冲突直接失败不跨券商回退。通用物理账户身份来自 `domain/domain/risk_capacity.py::broker_capacity_binding`；Longbridge 开仓候选使用 `opening_candidate_snapshot.v4`（携带 `broker_id`、`broker_account_id` 与用户绑定溯源），绝不把长桥 ID 存入 `futu_account_id`，同时保留 Futu v1/v2/v3 只读兼容。
- **PM 边界与担保隔离**：PM 传输位于惰性内置模块 `src/adapters/pm/`，共享异常与证据校验归核心 `src/application/portfolio_management_contract.py`；禁用时不加载，损坏或缺失明确报 `PORTFOLIO_MANAGEMENT_UNAVAILABLE` 且不影响无关命令。**PM 仅提供两项只读能力（出金现金流与非富途组合估值证据）；PM 补充估值仅用于外部资产估值与组合情景参考，不计作任何物理券商账户的可执行担保。**
- **安全与可选 SDK 准入**：`builtin_plugin_available` 在解析前逐级以 `is_symlink()` 检查相对路径与已知子模块（防止树外符号链接逃逸，同时允许 `current -> releases/<ver>` 发布根目录软链）。可选第三方 SDK（`requirements/feishu.txt` 配合 `-c constraints/server.txt` 供飞书 WebSocket 入站按需安装 `lark-oapi`；`requirements/longbridge.txt` 锁定 `longbridge==5.3.0`）由 `src/application/optional_sdk_selection.py` 按有效配置按需安装、冷启动零导入、启用缺失时明确失败。`om plugins list` 严格离线只读并对残留旧 `om-*-plugin` 分发包发出告警；升级、`verify_uv_install.py` 与 `release_environment.py` 均拒绝残留旧分发包；回退至 pre-v3 历史版本时委托目标版本自身解释器（`-I -B`）做只读校验。系统不提供插件市场、动态三方发现或热卸载；安装不等于启用（见 [安装指南](INSTALL.md) 与 [配置契约](../CONFIGS.md#可选能力与长桥账户)）。

### 4.2 内置插件规划与独立业务模块边界

统一按**业务领域**组织内置插件，按**独立职责**组织业务模块。下表基于基线 `13a2ad23c`（7 项内置能力）列出 R2.3 目标插件分组与现状差异：

#### 数据源与外部集成插件

| 目标插件 | 内部能力 | 当前状态（基线 `13a2ad23c`） |
|---|---|---|
| OpenD 行情 | 报价、期权链、历史行情、交易日历 | **现行已内置**（`market-opend`，`src/adapters/futu/market_opend/` + `src/ports/market_quote.py`、`src/ports/option_chain.py`） |
| 富途券商 | 资产、持仓、成交与推送 | **现行已内置**（`broker-futu`，`src/adapters/futu/broker_futu/` + `src/ports/broker_*.py`） |
| 长桥券商 | AP/REAL 股票与现金资产（可选 SDK `longbridge==5.3.0`） | **现行已内置**（`broker-longbridge`，`src/adapters/longbridge/`） |
| PM | 外部非富途资产估值与出金现金流资料（**非富途补充估值不计作任何物理券商账户的可执行担保**） | **现行已内置**（`pm`，`src/adapters/pm/`） |
| 财报日历 | 财报日期、覆盖完整性（A2a）；可信度映射（A2b） | A2a 现行位于 `src/adapters/futu/earnings_calendar.py` 与 `src/application/earnings_calendar.py`，待抽离独立接口；**A2b 财报可信度为预留能力，尚未落地** |
| 宏观日历 | 已排期宏观经济事件及时间（A3） | 现行位于 `src/application/macro_calendar.py`（及内置日历数据），待收拢为可替换接口 |
| 腾讯财经新闻 | 个股新闻采集与标准化（A4） | **预留规划能力，尚未落地**（当前仓库无实现） |

#### 策略插件

```mermaid
flowchart TB
  A["普通开仓插件（目标收拢）"] --> A1["CSP"]
  A --> A2["CC"]
  B["Wheel 选约插件（目标收拢）"] --> B1["Wheel Put"]
  B --> B2["Wheel Call"]
  C["持仓建议插件（现行已内置 position-advice）"] --> C1["提前止盈（close）"]
  C --> C2["Put 向下移仓（roll_down）"]
  C --> C3["Call 向上移仓（roll_up）"]
```

- **普通开仓插件（目标收拢）**：将 CSP 与 CC 统一归入同一开仓策略插件边界；现行位于 `domain/domain/engine/candidate_engine.py`、`domain/domain/strategy_core.py`、`src/application/sell_put_steps.py`、`src/application/sell_call_steps.py`。
- **Wheel 选约插件（目标收拢）**：负责已具资格分支的 Wheel Put / Wheel Call 选约；现行位于 `domain/domain/wheel/evaluation.py`、`src/application/wheel/scanning.py`。分支状态机（E2a）与采用意图（E2b）归独立业务模块，不由选约插件直接写入。
- **持仓建议插件（现行已内置 `position-advice`）**：位于 `domain/domain/position_advice/`，在同一插件内提供提前止盈（`policy.py`）、Put 向下移仓（`short_put_roll.py`）和 Call 向上移仓（`covered_call_roll.py`）。止盈与移仓共享证据但独立判定与输出；关闭 `position-advice` 时独立业务模块 G1（`domain/domain/position_risk_alerts.py`）继续独立运行。

#### 风险分析插件（目标收拢）

```mermaid
flowchart TB
  A["风险分析插件（目标收拢）"] --> B["跨财报提示（F1，现行核心）"]
  A --> C["宏观影响评估（F2，现行核心）"]
  A --> D["行情与交易成本风险（F3，现行核心）"]
  A --> E["异常风险核查（预留，未落地）"]
  E --> F["标的复查（F4a，预留）"]
  E --> G["逐约解释（F4b，预留）"]
```

- F1/F2/F3 当前分散在事件风险与简报渲染层，目标收拢至统一风险分析插件接口。
- **F4a（标的复查）与 F4b（逐约异常解释）为预留能力，尚未落地**。各子能力独立调用、独立配置、独立报告失败；**新闻采集或异常核查超时/失败不得阻塞其他风险提示或影响已封存策略决定**。

#### 通知渠道插件

- **飞书插件**（现行已内置 `feishu`，`src/adapters/feishu/`；长连接入站按需安装可选 SDK `lark-oapi`）、**微信插件**（现行已内置 `wechat`，`src/adapters/wechat/`；纯标准库）及后续扩展渠道。渠道插件仅负责传输适配、发送、卡片更新与回执规范化；提醒选择（H3a/H3b）归独立业务模块。

#### 独立业务模块（不强制插件化）

| 业务领域 | 独立业务模块 | 职责边界 |
|---|---|---|
| 账户 | 资产快照、账户聚合 | 单一物理账户资产归集与资格校验，不跨户拼池、不自算可开张数；PM 非富途补充估值仅作估值/情景参考，不计作实户可执行担保 |
| 定量计算 | 费用收益、波动率、行情变化比较 | 纯计算模块，只消费显式输入（其中 D3 行情变化比较为预留能力） |
| 组合分析 | 情景测算、集中度、压力测试 | 指派情景与 Greeks 网格测算，不决定担保扣减或持仓去留 |
| Wheel | 分支管理、采用意图管理 | 推导交割分支变化与意图消耗/版本校验，经账本权威事务提交 |
| 持仓 | 基础风险告警（G1） | 独立于持仓建议插件的到期/Pin Risk/除息/深度价内基础告警，不建议买卖 |
| 筛选 | 交互试算（E4）、可交易代表判定（H1a） | 假设条件下的合约筛选（不出账户推荐）与代表合约资格判定 |
| 决策 | 决策简报（H2）、简报与指派提醒选择（H3a/H3b） | 汇集可读决策视图与提醒选择规则，不补算额度或重跑策略 |
| 历史 | 成交关联（I1b）、实际绩效（I2） | 核实建议与成交的关联及按口径核算已发生交易绩效 |
| 研究 | 历史复盘（I3a）、配置审阅（I3b） | 只读历史证据复盘与配置参数对比，不修改生产状态 |

### 4.3 R2.2 业务职责清单归属与现状映射

R2.2 统计（42 项业务职责）：**沿用 21 项**（`A1、A2a、A3、B1、B2、B3、B4、C1a、C1b、C2a、C2b、D4、E2a、G1、G3、H3a、H3b、I1a、I1b、I2、I3b`）、**交接待理顺 16 项**（`C3、D1、D2、E1、E2b、E3、E4、F1、F2、F3、G2、H1a、H1b、H2、H4、I3a`）、**预留 5 项**（`A2b、A4、D3、F4a、F4b`），另列 **3 项共用支撑**（`S1–S3`）。下表严格区分“当前已有相关函数/局部实现”与“模块交接已完整落地”：

| 组别 | 编号与职责 | R2.2 分类 | R2.3 目标归属 | 现行状态与交接备注（基线 `13a2ad23c`） |
|---|---|---|---|---|
| **A 外部事实** | A1 市场观测 | 沿用 | 内置插件：OpenD 行情（经 `src/ports/`） | 现行已内置（`market-opend`） |
| | A2a 财报日历 | 沿用 | 内置插件：财报日历（目标独立接口） | 现行位于 `src/adapters/futu/earnings_calendar.py` 与 `src/application/earnings_calendar.py`，目标抽离独立接口 |
| | A2b 财报日期可信度 | 预留 | 内置插件：财报日历（扩展能力） | **预留（未落地）**，来源映射待定 |
| | A3 宏观日历 | 沿用 | 内置插件：宏观日历（目标独立接口） | 现行位于 `src/application/macro_calendar.py`，目标抽离独立接口 |
| | A4 个股新闻 | 预留 | 内置插件：腾讯财经新闻 | **预留（未落地）** |
| **B 账户与账本** | B1 账户资产 | 沿用 | 独立业务模块（账户）+ 券商/PM 插件输入 | 现行由 `broker-futu`/`broker-longbridge` 与 `src/application/portfolio_context_service.py` 提供实户资产；`pm` 提供非富途补充估值，**PM 补充估值不计作任何实户可执行担保** |
| | B2 成交接收 | 沿用 | 独立业务模块（成交接收去重）+ 券商插件 | 现行位于 `src/application/trades/auto_intake.py`、`src/application/trades/inbox.py` |
| | B3 期权账本与归属 | 沿用 | OM 内核（账本与事务） | 现行位于 `src/application/ledger/api.py` 与 `domain/domain/ledger/` |
| | B4 到期与交割核对 | 沿用 | 独立业务模块（生命周期核对）→ 经 B3 入账 | 现行到期自动结案与维护位于 `src/application/positions/auto_close.py`、`src/application/positions/maintenance.py`；交割与生命周期核对位于 `src/application/trades/lifecycle.py`、`src/application/trades/lifecycle_reconciliation.py`、`src/application/trades/close_reason_reconciliation.py` |
| **C 担保与额度** | C1a 出金预扣 | 沿用 | OM 内核（担保与额度） | 现行位于 `src/application/withdrawal_reserve.py` |
| | C1b 指派待扣款预留 | 沿用 | OM 内核（担保与额度） | 现行位于 `src/application/assignment_cash_reserve.py` |
| | C2a 可用担保与单项上限 | 沿用 | OM 内核（担保与额度） | 现行位于 `domain/domain/risk_capacity.py`（新开仓单户可用现金/持股担保上限唯一依据） |
| | C2b 原有 Call 持股覆盖 | 沿用 | OM 内核（担保与额度） | 现行位于 `domain/domain/risk_capacity.py::evaluate_covered_call_stock_coverage`，按全户旧 Call 总交割义务核验总持股覆盖，**仅用于 G3 中的 CC 上滚前置校验，不用于新开仓、G2 止盈或 Put 下移** |
| | C3 同轮额度分配 | 交接待理顺 | OM 内核（担保与额度） | **已有能力，交接待理顺**：分配函数位于 `domain/domain/risk_capacity.py`、`domain/domain/wheel_call_allocation.py`、`src/application/wheel/capacity.py`、`src/application/ledger/wheel_capacity.py`；`#1694` 已闭环 Wheel Put 原普通 CSP 请求（`ordinary_put_claims`）跨封存与登记复验交接（见 [第 6.2 节](#62-流程一普通开仓与-wheel-选约)） |
| **D 定量计算** | D1 合约费用与收益 | 交接待理顺 | 独立业务模块（定量计算） | **已有能力，交接待理顺**：核心计算位于 `domain/domain/fee_calc.py`、`domain/domain/engine/candidate_engine.py`，策略/持仓多入口复用与入参交接待统一收拢 |
| | D2 波动率计量 | 交接待理顺 | 独立业务模块（定量计算） | **已有能力，交接待理顺**：核心函数位于 `src/application/short_vol_metrics.py`、`domain/domain/vol_estimators.py`、`domain/domain/short_vol_assessment.py`，输入快照与策略消费交接待统一收拢 |
| | D3 行情变化比较 | 预留 | 独立业务模块（定量计算） | **预留（未落地）** |
| | D4 组合情景测算 | 沿用 | 独立业务模块（组合分析） | 现行位于 `src/application/portfolio_assignment_scenario.py`、`domain/domain/portfolio_greeks_stress.py` |
| **E 开仓与 Wheel** | E1 普通开仓策略（CSP/CC） | 交接待理顺 | 内置插件：普通开仓插件（目标收拢） | **已有能力，交接待理顺**：核心逻辑位于 `domain/domain/engine/candidate_engine.py`、`src/application/sell_put_steps.py`、`src/application/sell_call_steps.py`，插件接口及与 C3/H1a/H1b 的交接待理顺 |
| | E2a Wheel 分支管理 | 沿用 | 独立业务模块（Wheel）→ 经 B3 提交 | 现行位于 `domain/domain/wheel/projection.py`、`src/application/ledger/wheel_trade_companions.py` |
| | E2b Wheel 采用意图管理 | 交接待理顺 | 独立业务模块（Wheel）→ 经 B3 提交 | **已有能力，交接待理顺**：核心函数位于 `domain/domain/wheel/intents.py`、`src/application/ledger/wheel_commands.py`；`#1694` 已改为严格要求并校验封存快照中的 `ordinary_put_claims`，旧快照缺证据明确拒绝、不再静默回退 `[]`（见 [第 6.2 节](#62-流程一普通开仓与-wheel-选约)） |
| | E3 Wheel 轮转选约 | 交接待理顺 | 内置插件：Wheel 选约插件（目标收拢） | **已有能力，交接待理顺**：核心逻辑位于 `domain/domain/wheel/evaluation.py`、`src/application/wheel/scanning.py`，插件边界及与 C3 获配复核交接待理顺 |
| | E4 交互试算 | 交接待理顺 | 独立业务模块（筛选试算） | **已有能力，交接待理顺**：核心位于 `src/application/option_candidates.py`，与 CLI/`agent_tools` 适配层解耦及试算边界交接待理顺 |
| **F 风险分析** | F1 跨财报提示与备选 | 交接待理顺 | 内置插件：风险分析插件（目标收拢） | **已有能力，交接待理顺**：核心位于 `domain/domain/daily_decision_event_risk.py`，现仍耦合于简报生成链路，待抽离为独立风险分析交接 |
| | F2 宏观影响评估 | 交接待理顺 | 内置插件：风险分析插件（目标收拢） | **已有能力，交接待理顺**：核心位于 `domain/domain/macro_event_risk.py`，需显式保持从 B1 传分币种原始现金、从 C2a 分传开仓余款的输入边界（见下方复审补注），并从简报编排层抽离 |
| | F3 行情与交易成本提示 | 交接待理顺 | 内置插件：风险分析插件（目标收拢） | **已有能力，交接待理顺**：相关提示分散在候选与简报渲染层，待独立收拢至风险分析插件交接 |
| | F4a 标的复查 | 预留 | 内置插件：风险分析插件（异常核查） | **预留（未落地）**，触发条件与窗口待定 |
| | F4b 逐约异常解释 | 预留 | 内置插件：风险分析插件（异常核查） | **预留（未落地）** |
| **G 持仓监控** | G1 持仓风险告警 | 沿用 | 独立业务模块（持仓基础风险告警） | 现行位于 `domain/domain/position_risk_alerts.py`，独立于 `position-advice` 插件 |
| | G2 提前止盈 | 交接待理顺 | 内置插件：`position-advice`（独立判定） | **已有能力，交接待理顺**：已内置于 `domain/domain/position_advice/policy.py` 与 `src/application/close_advice_runner.py`（支持账本批次及 `user_provided` 临时仓位），但读取已存建议仍经 `src/application/agent_tools/position_advice_read_impl.py` 依赖简报查询且 CLI 经 `tool_execution.py` 中转，读写交接待理顺 |
| | G3 移仓建议（Put 下移/Call 上滚） | 沿用 | 内置插件：`position-advice`（独立判定） | 现行已内置于 `domain/domain/position_advice/short_put_roll.py`、`covered_call_roll.py` 与 `src/application/short_put_roll.py`；仅接受单个未到期有效账本批次，CC 上滚前置校验 C2b |
| **H 决策与交付** | H1a 可交易代表判定 | 交接待理顺 | 独立业务模块（筛选/资格） | **已有能力，交接待理顺**：已有资格与代表筛选逻辑，但与普通/Wheel 获配归零及简报/封存之间的显式交接待理顺 |
| | H1b 原决定封存 | 交接待理顺 | OM 内核（决策快照与审计） | **已有能力，交接待理顺**：已有快照封存函数（`src/application/opening_candidate_snapshot.py`、`src/application/wheel/candidate_snapshot.py`、`src/application/candidate_snapshot_manifest.py`）；`#1694` 已在 `wheel_candidate_snapshot.v3` 中显式封存并绑定当轮 `ordinary_put_claims`（覆盖 `binding`/`snapshot_hash`/`content_sha256`/schema，见 [第 6.2 节](#62-流程一普通开仓与-wheel-选约)） |
| | H2 决策简报 | 交接待理顺 | 独立业务模块（决策简报） | **已有能力，交接待理顺**：核心位于 `src/application/daily_decision_brief_service.py`，现仍耦合部分风险计算（F1–F3）并被持仓读取复用，待理顺单向只读交接 |
| | H3a 简报提醒选择 | 沿用 | 独立业务模块（决策提醒选择） | 现行位于 `domain/domain/daily_decision_brief.py`、`src/application/daily_decision_brief_renderer.py` |
| | H3b 指派提醒选择 | 沿用 | 独立业务模块（指派提醒选择） | 现行位于 `domain/domain/assignment_cash_notification.py`、`src/application/assignment_cash_notification.py` |
| | H4 渠道交付 | 交接待理顺 | 独立交付编排 + 飞书/微信渠道插件 | **已有能力，交接待理顺**：投递与内置渠道插件位于 `src/application/notification_fanout.py` 与 `src/adapters/{feishu,wechat}/`，但卡片回调权限仍依赖 `src/application/bot/control/`，交付/回调与 Bot 入站交接待理顺 |
| **I 历史与研究** | I1a 决策历史留存 | 沿用 | OM 内核（决策快照与审计） | 现行位于 `src/infrastructure/decision_history_sqlite.py` |
| | I1b 历史成交关联 | 沿用 | 独立业务模块（历史） | 现行位于 `src/application/decision_history.py`、`src/application/decision_history_results.py` |
| | I2 实际绩效 | 沿用 | 独立业务模块（历史） | 现行位于 `domain/domain/performance/`、`src/application/performance/` |
| | I3a 研究复盘 | 交接待理顺 | 独立业务模块（研究） | **已有能力，交接待理顺**：只读复盘模块位于 `src/application/research/`，跨版本封存快照与历史证据交接待统一理顺 |
| | I3b 配置审阅 | 沿用 | 独立业务模块（研究） | 现行位于 `src/application/reports/config_review.py` |
| **S 共用支撑** | S1 配置与能力准入 | 共用支撑 | OM 内核（配置与插件运行） | 沿用 `src/ports/`、`src/application/provider_admission.py`、`src/application/plugin_runtime.py` |
| | S2 运行编排 | 共用支撑 | 应用编排层 | 可复用 `src/application/multi_account_tick.py`、`src/application/pipeline_watchlist.py` |
| | S3 请求入口 | 共用支撑 | 原生 `./om` CLI（外部 Agent / 人工 / 定时任务） | **按 R2.3 收口**：不再将内部 Bot 纳入目标请求入口；现有 `src/interfaces/cli/` 待解除对 `agent_tools/` 与 `tool_execution.py` 的依赖，读已存建议不得先依赖生成 Markdown |

> **R2.2 复审补注（F2 宏观影响评估数据边界）**：F2 必须从 B1 取得持股与**分币种原始现金**，同币种覆盖率按 `原始现金 / 对应担保额` 计算；来自 C2a 的**开仓可用余款**另作余量检查，两项必须分开传递，不得混用。验收例：原始现金 `USD 10,500`、担保额 `USD 10,000`（覆盖率 `105%`）、开仓余款 `USD 500`，其余条件满足现行样例时应判为 `covered`（见 `domain/domain/macro_event_risk.py:157-193` 与 `tests/test_macro_event_risk.py:68-80`）。

---

## 5. 统一调用约定、接口契约与依赖方向约束

### 5.1 调用架构方案对比

#### 方案 A：模块自由直接调用（不采纳）

```mermaid
flowchart LR
  A["策略"] --> B["行情"]
  A --> C["波动率"]
  C --> B
  D["风险"] --> C
  D --> A
  A --> E["额度"]
```

- **否决原因**：易演化出循环依赖、重复取数和隐式业务流程；模块增多后耦合关系失控。

#### 方案 B：全部经由内核中央调度（不采纳）

```mermaid
flowchart TB
  A["策略"] <--> K["内核调度器"]
  B["行情"] <--> K
  C["波动率"] <--> K
  D["风险"] <--> K
  E["额度"] <--> K
```

- **否决原因**：内核被迫理解所有业务语义，纯计算也要注册和转发，等同于拆掉旧 Bot 工具执行器后在内核里重新造一个更大的中央调度器。

#### 方案 C：分层直接调用 + 应用编排 + 内核守护受保护状态（推荐采纳）

```mermaid
flowchart TB
  O["应用编排层"] --> A["行情接口"]
  O --> B["策略接口"]
  O --> C["风险接口"]
  B --> D["纯计算模块"]
  C --> D
  O --> K["OM 内核（额度与账本）"]
```

- **采纳理由**：纯计算直接调用，跨模块多阶段流程集中在应用编排层清晰可见，关键写入由内核权威接口集中保护；配套硬约束为严格执行单向依赖方向，禁止绕过公开接口或直改其他模块数据表。

### 5.2 四类调用规则

| 调用类别 | 调用方式 | 硬约束 |
|---|---|---|
| 1. 纯计算 | 通过公开类型化接口**直接调用** | 只使用显式传入数据；禁止隐式读账户、拉行情、写状态或发通知 |
| 2. 外部数据与可替换插件 | 启动或请求装配阶段按配置**注入标准接口**，业务期直调接口 | 注册与准入可经内核完成；消费者只依赖抽象接口，不感知具体供应商实现 |
| 3. 跨模块多阶段业务流程 | 由**应用编排层**组织 | 编排层串联事实准备、策略调用、封存与下游传递；策略不自找券商或账本，风险不重跑策略 |
| 4. 受保护共享状态变更 | 必须调用**OM 内核权威接口** | 覆盖成交入账、资金预留/释放、Wheel 意图登记、同轮额度分配、正式决策封存与受保护业务状态变更；严禁直改其他模块数据表 |

### 5.3 内部类型化接口、上下文与结果契约（设计示意）

> **实现状态声明**：本小节中的 Python `Protocol`、`RunContext` 与跨模块结果字段表属于 **R2.3 目标设计示意**，用于约束后续分阶段改造的接口形态，**不代表当前基线（`13a2ad23c`）已存在同名类或全部模块已完成迁移**。

```python
# 目标接口示意（规划形态，非当前源码现存符号）
class VolatilityService(Protocol):
    def measure(self, request: VolatilityRequest) -> VolatilityResult:
        ...

class PositionAdvicePlugin(Protocol):
    def evaluate_close(self, request: CloseRequest) -> CloseResult:
        ...
    def evaluate_roll_down(self, request: RollDownRequest) -> RollResult:
        ...
    def evaluate_roll_up(self, request: RollUpRequest) -> RollResult:
        ...

@dataclass(frozen=True)
class RunContext:
    run_id: str
    as_of: datetime
    config_version: str
    deadline: datetime
```

- **禁用万能调度反模式**：明确禁止 `kernel.call("模块名", payload)` 这类弱类型字符串分发器，避免削弱静态类型约束并退化为中央瓶颈。
- **轻量上下文原则**：`RunContext` 仅携带跨层必需的运行元信息；账户身份、授权凭证与业务快照按接口需要显式传入，避免巨型上帝上下文传遍全系统。
- **跨模块结构化结果语义（目标设计示意）**：纯计算直接返回强类型结果；跨业务能力目标统一包含 `status`（执行/数据完整性）、`data`（领域强类型结果）、`evidence`（来源与引用）、`as_of`、`valid_until`、`issues`（缺口与原因）、`version`（契约/规则版本）。
- **核心原则：严格区分“执行/数据状态”与“业务结论”**（优先级高于字段命名统一）：

| 业务场景 | 执行/数据状态 | 业务结论 |
|---|---|---|
| 完整筛选后无合格合约 | `ok` | 空集合（合法零候选） |
| 行情获取失败 | `unavailable` | 未知 |
| 止盈条件尚未触发 | `ok` | 持有（`hold`） |
| 移仓仅检索部分候选范围 | `partial` | 覆盖不足（保留缺口说明） |
| 完整核验后可用额度不足一张 | `ok` | 零张 |
| 额度或预留证据缺失 | `unavailable` | 未知（严禁按零张或无限处理） |

### 5.4 内外部调用分离与现行 CLI 契约

- **内部调用**：进程内直接传递 Python 类型化对象；**任何内部业务模块不得反向通过子进程调用 `./om` CLI**。
- **外部调用（现行契约）**：外部 Agent、人工与定时任务统一复用现行原生 `./om` CLI 与离线自描述（如 `./om --schema`、`./om position-advice --schema`）。现行 `om_envelope` JSON 回执契约保持向后兼容：

```json
{
  "schema_version": "1.0",
  "tool_name": "...",
  "ok": true,
  "data": {},
  "warnings": [],
  "error": null,
  "meta": {}
}
```

后续改造中，结构化业务状态、证据与版本契约在对应 `data`（或 `--schema` 声明的 `native_json` 载荷）内演进，不破坏既有外部消费方。

### 5.5 模块依赖方向约束与静态门禁

| 调用关系 | 是否允许 | 约束说明 |
|---|---|---|
| 策略调用费用计算（D1） | 允许 | 纯计算直接调用 |
| 策略调用波动率计算（D2） | 允许 | 纯计算直接调用 |
| 风险分析调用新闻/事件标准接口 | 允许 | 经注入接口，不依赖具体供应商实现 |
| 应用编排层组合多个插件与业务模块 | 允许 | 编排层唯一拥有多阶段串联职责 |
| 业务模块/插件调用内核公开接口 | 允许 | 经公开门面，遵守事务与权限边界 |
| 插件直接导入其他插件实现 | **禁止** | 现有双边 `futu <-> longbridge` 隔离门禁已落地 |
| 普通开仓策略直接运行 Wheel 策略 | **禁止** | 两者通过应用编排与内核额度分配协作 |
| 风险分析模块重新运行选约 | **禁止** | 风险分析只消费已封存决定与自身证据 |
| 决策简报模块补算交易额度 | **禁止** | 简报只消费已核定的额度与封存结果 |
| 业务模块反向调用 `./om` CLI | **禁止** | 内外部调用严格单向分离 |
| 插件或业务模块直接修改账本数据库 | **禁止** | 账本写操作必须经 `src/application/ledger/api.py` 权威事务 |
| OM 内核依赖具体策略或厂商实现 | **禁止** | 保持 `domain/` 零反向依赖与 `src/ports/` 纯标准库叶约束 |

上述约束与现行静态门禁对齐：`scripts/guardrails_check.py --check-provider-boundaries`、`scripts/generate_dependency_graph.py --check`（要求生产模块 `cycles = 0`）与 `tests/test_option_positions_legacy_retirement.py`（账本 `ledger.api` 边界门禁）。

---

## 6. 核心运行链路、三大业务流程与失败隔离

以下第 6.1 节记录基线 `13a2ad23c` 的核心运行入口与模块协作骨架；第 6.2–6.4 节通过三个关键业务流程验证 R2.3 的调用方向、两步额度不变式、基线差距与失败隔离语义。流程中涉及的历史状态（旧账本、旧回执、上次成功核查）均指**调用开始时已有的版本**，本轮仅单向传递，不回溯重跑上游。

### 6.1 现行运行入口与子流程骨架

#### Tick 编排与单账户执行

```text
./om run tick --config <runtime-config.json>
-> src.interfaces.cli.main -> src.application.multi_account_tick.run_tick / main
   -> config contract + run/idempotency context (tick_run_context)
   -> project/load/phone-verify/watchdog guard (tick_guard_flow)
   -> run workspace & required_data root (tick_run_workspace)
   -> trading-day & scheduler decision (tick_scheduler_context)
   -> ordered concurrent per-account execution (tick_account_execution -> account_run.run_one_account)
      -> required_data prefetch (含经 MarketQuotePort 预热的财报日历快照)
      -> pipeline_runtime -> pipeline_watchlist -> pipeline_symbol -> scan_sell_put / scan_sell_call
         -> candidate_scanning -> domain.domain.engine.candidate_engine
      -> optional close advice & independent roll advice
      -> account metrics & notification text
   -> quiet-hour & notification delivery (tick_notification_flow)
   -> final run state & audit writes
```

- 过期持仓维护是独立的 `option-positions auto-close-expired` 服务/定时任务（`src/application/positions/auto_close.py`、`src/application/positions/maintenance.py`），不属于 Tick 的单账户扫描阶段。
- 正式候选筛选与排序唯一归属 `domain.domain.engine.candidate_engine`（输入归一化、硬门槛、收益底线、风险过滤、排序），适配器禁止平行实现排序；策略术语唯一集中于 `domain.domain.strategy_vocab`。
- 财报日历与宏观事件在排序外独立准备：`src.application.multi_tick.required_data_prefetch` -> `MarketQuotePort.prefetch_earnings_calendars`（`src.adapters.futu.earnings_calendar`）-> `<required_data>/earnings_calendar/<market>.json` -> `src.application.earnings_calendar` 校验 -> `domain.domain.daily_decision_event_risk` / `domain.domain.macro_event_risk`（宏观日历加载位于 `src.application.macro_calendar`，短期波动评估位于 `domain.domain.short_vol_assessment`）。缺失或不完整覆盖必须显式保留，不得静默视作无风险。

#### 账本、持仓与成交边界

- 持久化持仓模型为 `trade_events -> projection (domain.domain.ledger.projection) -> position_lots`（事件编码位于 `src.application.ledger.event_codec`，字段构造位于 `domain.domain.ledger.position_fields`）。Feishu `option_positions` 不是 bootstrap 输入、同步目标、策略输入或稳态真相源。
- `src.application.ledger.api` 是全部非账本代码的唯一公开应用边界（写命令位于 `commands.py`，查询位于 `queries.py`，类型化视图位于 `views.py`）。`positions`、`trades`、CLI、工具与流水线禁止直接导入账本内部 `service`/`preflight`/`resolver`/`writer`/`publisher`/`repository` 模块；平仓统一共享 `CloseTargetResolution`（手工单 lot 严格定位、券商精确 FIFO、自动结案校验显式现存 lot；聚合 `position_key` 仅只读）。
- Trade Intake（`src/application/trades/`）独立负责 OM 成交回执、幂等、重试、费用与原生生命周期记账，不再构造、派发或恢复 PM 持仓刷新（详见 [FUTU_TRADE_HOLDINGS_SYNC.md](FUTU_TRADE_HOLDINGS_SYNC.md) 与 [LEDGER_ARCHITECTURE.md](LEDGER_ARCHITECTURE.md)）。

#### Research 与启动隔离

- `./om research collect` 与 `./om research archive inventory|pull|verify`（`src.interfaces.cli.research` -> `src.application.research`）是独立离线只读取证模块，不得修改运行配置、通知、账本、成交或在线调度（`collect` 仅在 `--write-outputs --confirm` 时写证据，`archive pull` 默认预演、仅 `--write` 写本地归档）。
- **Research Startup Boundary**：Research 不得成为普通 CLI 命令或生产 Tick 的启动前置；包级转发器仅在被调用时惰性加载真实 owner；`src.application.research.redaction` 作为纯脱敏函数供 Bot 与支持包共享。

#### 可显式启用的期权绩效查询边界

- 原生 `./om` CLI 与内置 Bot 经 `src/application/agent_tools/materialization_impl.py::option_performance_report_tool` 路由：未设置服务 URL 时直调 `performance.query`；显式服务模式经唯一 HTTP 客户端访问 loopback `performance.query_http`（服务端仍调 `performance.query`）。查询仅经 `ledger.api` 严格只读事件快照进入既有投影/归约，不触发 bootstrap 或修复，故障无本地回退，保持同仓同账本（详见 [OPTION_PERFORMANCE_DESIGN.md](OPTION_PERFORMANCE_DESIGN.md#explicit-loopback-query-service)）。

### 6.2 流程一：普通开仓与 Wheel 选约

```mermaid
flowchart TB
  A["开仓应用编排服务"] --> B["同轮行情与账户资产快照"]
  B --> C["费用与波动率计算（D1/D2）"]
  B --> D["内核担保与单项上限（C2a）"]
  C --> E["普通开仓插件（E1：CSP/CC）"]
  C --> F["Wheel 选约插件（E3：Put/Call）"]
  D --> E
  D --> F
  E --> G["内核同轮统一额度分配（C3）"]
  F --> G
  G --> H["策略按获配量复核经济条件"]
  H --> I["额度确认与可交易代表判定（H1a）"]
  I --> J["内核封存原始决定（H1b）"]
  J --> K["风险分析插件（F1-F3；F4 预留）"]
  J --> L["决策简报（H2）→ 留存（I1a）与提醒（H3a/H4）"]
  K --> L
```

**关键不变式与基线差距（依据 `domain/domain/risk_capacity.py`、`src/application/wheel/capacity.py`、`src/application/ledger/wheel_capacity.py`、`src/application/ledger/wheel_commands.py`、`src/application/wheel/candidate_snapshot.py`、[WHEEL_STRATEGY_PRD.md](WHEEL_STRATEGY_PRD.md)）：**

1. **共享同轮证据，策略互不调用**：普通开仓与 Wheel 消费同一轮冻结行情与资产快照，彼此不直接调用。新开仓单项上限**仅依赖 C2a**（单户可用现金/持股担保）；**C2b（原有 Call 持股覆盖核验）不参与新开仓上限**，仅用于 [第 6.3 节](#63-流程二持仓建议与基础风险告警) G3 中的 CC 上滚前置校验。
2. **物理账户隔离与先扣占用**：同物理账户按合格担保汇率合并可执行资金，不同实户严禁拼池，展示汇率不授予担保资格；**PM 补充估值仅用于外部非富途资产估值参考，不计作任何物理券商账户的可执行担保**。先扣出金预扣（C1a），再扣三桶按张互斥 Short Put 预留（未平仓 / 待归属 / 指派待扣款 C1b）及有效 Wheel 意图，券商先扣而核销未完成时保留保守预留，核销失败不得静默释放。异常币种仅在明确隔离时按严格单币种规则处理未污染币种；已知负缺口缺汇率立即 fail closed。
3. **两步额度分配（仲裁与经济复核分离）**：
   - **Call 方向**：C3 按同户同标的净股数**先分 Wheel Call 再分普通 CC**（允许部分分配）。E3 只按提议张数复核经济条件，拒绝则该份归零、本轮不重分；普通 CC 实得零张时，H1b 保留选约与归零原因，H1a 不列为可交易代表。
   - **Put 方向**：E1 先形成普通 CSP 结果；C3 按现行口径先计普通请求，仅从余额为 Wheel Put 提议足额或较少张数。E3 对给定张数复核本金锚与费用（不重跑候选池、不逐张下调试探），通过后扣减，拒绝则归零；普通推荐间不承诺可同时成交。
   - **登记 Wheel Put 复验（已落地 `#1694` 交接闭环，不代表线上生产已更新）**：
     - **合同与实现**：依据 [WHEEL_STRATEGY_PRD.md](WHEEL_STRATEGY_PRD.md)（第 1059–1089 行）与 R2.2，扫描结束由 `src/application/wheel/capacity.py::finalize_wheel_put_capacity` 输出经 `domain/domain/risk_capacity.py::validate_ordinary_put_claims` 校验排序的当轮普通 CSP 请求 `ordinary_put_claims`（含显式 `[]`），经 `src/application/pipeline_watchlist.py` 传入 `src/application/wheel/candidate_snapshot.py::seal_wheel_candidate_snapshot` 显式写入 `wheel_candidate_snapshot.v3.json` 并纳入 `binding`/`snapshot_hash`/`content_sha256` 与 schema 校验（含可执行 Put 候选时缺少 `ordinary_put_claims` 拒绝封存；Call-only 快照保持兼容不要求该字段）。登记 Wheel Put 意图时，`src/application/ledger/wheel_commands.py::_create_wheel_put_intent` 在 SQLite 事务内严格要求并校验 `candidate_snapshot["ordinary_put_claims"]`（旧快照缺证据直接拒绝、绝不静默补 `[]`），结合冻结现金/汇率凭据与事务内重读的账本占用/有效意图，调用 `revalidate_selected_wheel_put_candidate_from_rows(..., ordinary_put_claims=...)` 仅复验所选 Put，并保留金额、数量、币种与 `capacity_identity_hash` 校验，不重跑选约也不把当轮普通推荐转为持久预留。
4. **封存与下游隔离**：风险分析（含未来异常新闻核查）失败、迟到或超时，**不得改变已封存的策略决定（H1b）**；简报（H2）在截止前汇总已有内容，渠道投递（H4）成败不改变推荐与历史留存（I1a）。

### 6.3 流程二：持仓建议与基础风险告警

```mermaid
flowchart TB
  A["持仓应用编排服务"] --> B["账本持仓快照（B3）"]
  A --> C["行情快照（A1）"]
  B --> D["独立业务模块：基础风险告警（G1）"]
  C --> D
  B --> E["持仓建议插件（position-advice）"]
  C --> E
  T["临时手工仓位（user_provided，仅限 G2）"] -.-> G
  E --> G["提前止盈判定（G2：close）"]
  E -->|单个未到期有效账本批次| H1["Put 向下移仓（G3：roll_down）"]
  E -->|单个未到期有效账本批次| H2["Call 向上移仓（G3：roll_up）"]
  F["原有 Call 持股覆盖核验（C2b，仅用于 CC 上滚）"] --> H2
  G --> I["结构化持仓报告"]
  H1 --> I
  H2 --> I
  D --> I
```

**关键边界、现行实现与检验例：**

- **同插件、独立判定与现行策略边界**：内置 `domain/domain/position_advice/`（默认 `close_advice.enabled: false`）同时承载提前止盈（`policy.py`，默认 `remaining_yield_capture.v4`，可显式回退 `v3`）、Put 向下移仓（`short_put_roll.py`）与 Call 向上移仓（`covered_call_roll.py`）。`src/application/close_advice_runner.py` 装配输入、报价、质量标志与富途费用，定时 Tick 与主动评估复用同一封存 runner，保留 `not_evaluable` 并输出带完整性清单的报告；止盈仅产出 `close` / `hold` / `not_evaluable`，不配对历史组合腿、不替代或阻塞独立判定的移仓建议（完整合同见 [CLOSE_ADVICE_CONTRACT.md](CLOSE_ADVICE_CONTRACT.md)）。
- **临时仓位与有效账本批次边界**：G2（提前止盈）既可评估账本未平仓批次，也支持临时手工输入仓位（`input_source=user_provided`，不得携带 `lot_id`/`record_id`，不写账本，见 `src/application/close_advice_runner.py:1972`、[CLOSE_ADVICE_CONTRACT.md](CLOSE_ADVICE_CONTRACT.md)）；**G3（移仓建议，含 Put 下移与 Call 上滚）只接受单个未到期有效账本批次**（`src/application/short_put_roll.py:631-634` 通过 `select_ledger_positions` 强制校验单个 `open short` 账本 lot，第 654–656 行对 `expiry <= today` 返回 `old_position_not_active`）。因此，临时仓位可按 G2 评估止盈，但**不能**进入 G3 移仓。
- **C2b 仅用于 G3 中的 CC 上滚**：C2b（`domain/domain/risk_capacity.py::evaluate_covered_call_stock_coverage`）按同物理账户/券商/标的/币种合并核验**全户全部未平仓 Short Call（含已到期尚待交割结案者）的总交割股数义务**能否由**总持股库存（`quantity`）**覆盖，**仅作为 G3 中 Call 向上移仓（`roll_up`）的前置核验**，不是新开仓上限（C2a）、G2 提前止盈或 G3 Put 向下移仓的前置条件，也不分配新增股数。
- **C2a vs C2b 检验例（100 股锁定边界）**：同一物理账户持有某标的 **100 股**正股，且全部被现有 **1 张 Short Call（乘数 100）**锁定（`shares_total = 100`、`shares_locked = 100`、`shares_available_for_cover = 0`）：
  - **新开仓上限（C2a，`domain/domain/risk_capacity.py::compute_sell_call_share_capacity`）**：可用覆盖股数为 `0`，新增 CC 可开张数为 **0 张**（`covered_contracts_available = 0`、`accepted = False`）；
  - **原有 Call 覆盖（C2b，`domain/domain/risk_capacity.py::evaluate_covered_call_stock_coverage`）**：以总持股库存 `inventory = 100` 核对全户现有 Short Call 总交割义务 `required_shares = 100`，判定 `status = "covered"`（**覆盖该 1 张旧 Call**，允许进入 CC 上滚评估，但仍不释放任何新增开仓股数）。
- **基础告警解耦**：关闭持仓建议插件（`close_advice.enabled: false`）或该插件不可用时，独立业务模块 **基础风险告警（G1，`domain/domain/position_risk_alerts.py`）** 仍正常运行，不受止盈/移仓开关影响。
- **读取交接差距**：目标要求读取已持久化的持仓建议直接消费结构化结果、不依赖生成 Markdown；现行 `position-advice read` 仍经 `src/application/agent_tools/position_advice_read_impl.py` 复用简报查询，待阶段二/四解耦。

### 6.4 流程三：成交入账与 Wheel 伴生更新

```mermaid
flowchart TB
  A["券商成交推送/补录或人工录入"] --> B["成交接收与去重（B2）"]
  B --> C["账本原子事务入口（B3）"]
  C --> D["成交归属核验"]
  D --> E["Wheel 分支变化计算（E2a）"]
  D --> F["有效意图消耗计算（E2b）"]
  E --> G["单一账本事务原子提交"]
  F --> G
  D --> G
  G --> H["入账回执"]
  H --> I["通知交付（H4）"]
```

- **单一记账入口与事务原子性**：B3（`src/application/ledger/api.py`）是唯一记账事务入口；E2a（分支管理）与 E2b（意图管理）仅读取事务前状态及本次已核事实推导伴生状态变化，**不调用 E3（轮转选约）**，也不自行提交半笔交易。
- **部分交割与保守归属**：例如活跃 Wheel Call 持有 200 股仅交付 100 股时，新 `pending_decision` Put 子分支仅对应实际交付的 100 股，原分支按其余 100 股与未平占用重算（见 `src/application/ledger/wheel_trade_companions.py:586` 与 `domain/domain/wheel/projection.py`）。无显式意图时若满足唯一合法证据仍可自动归属，无法确定则保留待归属占用。
- **通知与记账解耦**：渠道通知投递失败或结果未知，**绝不回滚已确认提交的账本成交事务**。

### 6.5 失败隔离与降级原则

| 故障或边界场景 | 必须保持的行为 | 禁止行为 |
|---|---|---|
| 行情中断 / 不可用 | 新选约可失败并明确标 `unavailable`；已有证据齐全的查预留、取消意图、结束待决定分支与已证交割入账不受新选约阻塞（资金查询仍须核验余额与汇率） | 禁止以旧报价或猜测值冒充实时行情，禁止将未运行/失败记作零候选 |
| 新闻采集或风险分析超时/失败 | 仅影响对应风险提示项并独立上报缺口；已封存策略决定与简报主流程继续完成 | 禁止阻断策略封存，禁止拖垮其他风险提示 |
| 关闭 `position-advice` 插件 | 跳过止盈与移仓评估；基础风险告警（G1）、开仓扫描与历史读取继续工作 | 禁止连带关闭基础风险告警或破坏普通扫描 |
| 通知渠道投递失败 / 未知 | 保留冻结内容与独立投递回执状态（失败可按规则重试、未知冻结人工核对） | 禁止回滚已确认成交或改写已封存推荐 |
| 额度证据缺失 vs 额度不足 | 额度证据缺失返回 `unavailable`（结论未知）；额度完整核验不足返回 `ok`（可开零张） | 禁止将未知预留/缺汇率降级为 `0.0` |

---

## 7. 配置、运行时状态与代码改动指引

### 7.1 配置与运行时目录契约

- 唯一人工编辑源为 `config.yaml`；代码默认值归 `src/application/config_defaults.py::DEFAULT_CONFIG`，YAML 覆写由 `src/application/config_yaml.py` 编译，共享分区辅助由 `src/application/config_sections.py` 提供（避免 loader/validator 循环依赖）。
- 运行时消费生成的市场快照（`config.us.json`、`config.hk.json`）而非直接修改 `config.yaml`；首次初始化使用 `src/application/config_yaml_init.py`。旧 JSON 编辑与迁移命令已退役；生产升级缺少可用 YAML 源时 fail closed。
- 运行时本地目录显式分离：共享状态 `output_shared/state/`、分账户输出 `output_accounts/<account>/`、单轮快照 `output_runs/<run_id>/`、缓存 `cache/`。

### 7.2 代码改动归属指引

- 纯确定性业务规则放入 `domain/domain/`；
- 纯标准库提供方协议与中性 DTO 放入 `src/ports/`；
- 厂商/集成/渠道适配器放入 `src/adapters/`（统一经 `src/application/provider_admission.py` 或 `src/application/plugin_runtime.py` 准入）；
- 用例编排放入 `src/application/`；
- 共享中性低层工具（游标、HTTP/JSON、SQLite/存储、凭据、汇率）放入 `src/infrastructure/`；
- 原生 CLI 与入站参数/响应适配放入 `src/interfaces/`；
- 跨层迁移优先采用保门面小步演进，同步补齐边界测试，并在落地后**直接在本文对应章节更新现状并收掉差距**。

---

## 8. 分阶段演进路线、未决项与验收标准

### 8.1 六阶段演进顺序

不以首步大规模搬迁目录或重写插件框架开局；先冻结接口与真实依赖，再逐阶段收敛（每完成一阶段即就地更新本文对应章节）：

| 阶段 | 目标 | 核心工作与前置边界 |
|---|---|---|
| **阶段一：明确公共接口** | 冻结边界契约 | 定义模块职责、核心类型、结果状态/结论语义、依赖方向与副作用边界 |
| **阶段二：解除 Bot 耦合** | 剥离现行 CLI 与运行链路对 Bot 私有层的依赖 | 将业务查询、权限与写入保护、成交在途归属恢复迁出至业务模块与内核；核实生产入站命令与卡片回调实际使用后，再逐步退役 `tool_execution.py`、`agent_tool_registry.py`、`agent_tools/*` 及无消费者 Bot 代码 |
| **阶段三：收拢基础业务模块** | 固化纯计算与共享事实边界 | 收拢费用、波动率、组合情景测算、账户资产快照与担保/额度计算接口；Wheel Put 登记复验快照交接（R2.2 `#1694`）已在源码闭环；保持 F2 原始现金与 C2a 余款分传 |
| **阶段四：收拢策略插件** | 形成完整独立策略能力 | 将普通开仓（CSP/CC）、Wheel 选约（Put/Call）与已内置的持仓建议（止盈/移仓）分别收拢至清晰插件接口，保持 G1 基础告警独立 |
| **阶段五：独立风险分析** | 解耦风险解释与简报渲染 | 将 F1–F3 从简报/渲染层迁出为独立风险分析插件；待下方未决项定稿后，再独立评估并接入预留的 A4 新闻与 F4a/F4b 异常核查 |
| **阶段六：验证业务独立性** | 全维独立验收 | 逐项验证模块独立调用、关闭插件隔离、供应商替换、历史回放复算与失败降级 |

### 8.2 仍待决策项（不影响现行交易合同）

1. **异常风险核查（预留 A4 / D3 / F4a / F4b）**：触发阈值、七天回查边界、基准缺失或采集失败后是否重查、迟到结果何时展示。
2. **财报日期可信度（预留 A2b）**：具体来源字段与可信度分级映射。
3. **生产入站与卡片回调实证**：核实目标生产主机实际启用的飞书/微信斜杠命令、指派待扣卡片回调及历史操作存储兼容期限，再确定阶段二可安全退役的精确范围。

### 8.3 架构落地验收标准

各阶段验收须同时满足以下可验证条件（线下以隔离测试与静态门禁验证；涉及生产切换须另行单独授权与实机验收）：

1. **依赖门禁**：`scripts/generate_dependency_graph.py --check` 维持生产模块 `cycles = 0`；`scripts/guardrails_check.py --check-provider-boundaries` 及账本门禁全部通过，新增禁止依赖边均有静态或单测拦截。
2. **CLI 去耦合**：原生 `./om` 命令直接调用目标应用编排与业务模块，不再经过 `tool_execution.py` 或 Bot 私有注册表；既有 `--schema` 与 JSON 回执兼容性测试全部通过。
3. **插件可独立启停与替换**：关闭 `position-advice` 时 G1 基础风险告警、开仓扫描与历史查询零回归；替换行情/新闻/渠道适配器仅在装配边界发生，核心业务与领域单测零改动通过。
4. **状态语义保真**：覆盖完整零候选、行情不可用、部分覆盖、额度不足与额度证据缺失、新闻超时不破坏已封存决定、通知失败不回滚成交等全部正反例测试。
5. **业务合同等价**：现行开仓筛选、两步额度分配（含 C2a vs C2b 100 股锁定边界与 Wheel Put 复验）、F2 宏观现金覆盖、Wheel 交割伴生、止盈与移仓、出金预扣、指派扣款预留及绩效回归测试保持等价通过。

---

## 9. 关联专题与权威文档

- 全仓文档权威索引：[INDEX.md](INDEX.md)
- 产品域与用户任务：[PRODUCT_ARCHITECTURE.md](PRODUCT_ARCHITECTURE.md)
- 开仓策略口径与 Combo 退役说明：[STRATEGY_ARCHITECTURE.md](STRATEGY_ARCHITECTURE.md)
- 交易与期权持仓账本契约：[LEDGER_ARCHITECTURE.md](LEDGER_ARCHITECTURE.md)
- 共享源码入口与事实归属：[API_INDEX.md](API_INDEX.md)
- 外部 Agent 原生 CLI 单一入口：[SKILL.md](../SKILL.md) 与 [TOOL_REFERENCE.md](TOOL_REFERENCE.md)
- 现行能力面、控制面与 Bot 历史档案：[OM_AGENT_CAPABILITY_MAP.md](OM_AGENT_CAPABILITY_MAP.md)、[INBOUND_CONTROL.md](INBOUND_CONTROL.md)、[BOT_DESIGN.md](BOT_DESIGN.md)
- 静态边界与门禁规范：[GUARDRAILS.md](https://github.com/liuxie066/options-monitor/blob/main/docs/GUARDRAILS.md)
