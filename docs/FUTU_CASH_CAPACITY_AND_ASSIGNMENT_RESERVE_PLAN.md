# OM Futu 资金容量、指派扣款预留与提现核验实施计划

> **文档性质（历史实施计划）**：本文记录基线 `d788361195f445a1c59aa9793b9b2596bbb8a377` 的阶段性实施计划（文中部分文件路径为 WU-3/WU-4 之前路径）。现行权威合同请以 [ASSIGNMENT_CASH_RESERVES.md](ASSIGNMENT_CASH_RESERVES.md)、[WITHDRAWAL_RESERVES.md](WITHDRAWAL_RESERVES.md) 与 [ARCHITECTURE.md](ARCHITECTURE.md) 为准。

- **工作树**：`<worktree>`（独占开发工作树）
- **分支与基线**：`cindy/thoughtful-goldberg` @ `d788361195f445a1c59aa9793b9b2596bbb8a377`（与 `main` / `origin/main` 一致，初始工作树干净）
- **授权边界**：仅本地计划编制、独立 Plan Review、本地开发、配套文档、隔离测试、独立 Code Review 与返修；禁止 commit、push、PR、GitHub 写入、合并、发布、部署、真实账户/生产/账本/交易操作、实际外发通知或修改线上调度，禁止改动主工作区及其他工作树。
- **遵循规范与经验**：`AGENTS.md`、`LESSONS.md`（含只读参考 L003 跨币种共享资金四层口径与异常隔离、L004 Wheel 分支/推荐/显式意图/成交严格分层）、`docs/WITHDRAWAL_RESERVES.md`、`docs/candidate_strategy.md`、`docs/OPTION_NOTIFICATION_EXPERIENCE_PRD.md`、`docs/OPTION_CLOSE_REALTIME_DESIGN.md`、`docs/WHEEL_STRATEGY_PRD.md`。

---

## 1. 目标与已确认范围（Binding Scope Contract）

1. **适用范围与券商归属**
   - 仅针对 **Futu** 账户；同一物理 Futu 账户内港美市场共享资金池，严禁跨物理账户或跨券商拼池。
   - **长桥（Longbridge）** 既有行为完全保持不变，不引入长桥逻辑回归。
   - **账户配置决定券商**：资金路径统一由账户配置（`account_settings.<account>.type` / `resolve_account_broker`）解析券商；`market`（`us` / `hk`）不得作为 `broker` 过滤条件导致期权持仓担保漏算；当调用方显式传入与账户配置冲突的券商时必须明确拒绝（fail closed）。
   - 仅修复资金路径，不做 `#1626` CLI 重构或 `#1625` 泛重构。
   - 日报与资金查询优先展示账户经济汇总（折 CNY），同时保留原币明细供核对；清晰区分“经济汇总（折 CNY）”“目标市场实际容量（合约原币有效池）”与“券商现金购买力（仅诊断）”；不改变现有汇率政策与可选 haircut 政策，避免重复换算；保留既有公共接口字段兼容及缺口提示。

2. **Futu 资金公式、有符号在途、聚合一次计入与三桶按张互斥**
   - 本人 Futu 账户内基金均为货币基金。
   - **总资金构成**：`原币现金（含负数，cn_cash / hk_cash / us_cash） + 聚合基金汇总（fund_assets，展示币种计一次） + 有效有符号 pending_asset 净额（展示币种，正/零/负均算，计一次）`。
   - 聚合字段（`fund_assets`、`pending_asset`）按展示币种计一次，**不能当作原币现金明细**；不对 `pending_asset` 分类、截零（负值合法且必须扣减）或再叠加逐笔在途推断；无效值或缺失非零值绝不以 0 补齐，直接按影响范围 fail closed。
   - 用户自备担保现金估算与券商购买力（`cash_power_by_currency`）严格区分。
   - **扣减层次**：
     1. 先扣 **提现预扣（withdrawal_reserve）**；
     2. 再扣三类 **按张互斥** 的 Short Put 资金预留：
        - 未平仓 Short Put 担保（`open`）；
        - 到期/零价平仓待归属 Short Put 担保（`pending_attribution`）；
        - 已指派待扣款确认预留（`assigned_pending_confirmation`）；
     3. 既有已生效的显式 Wheel Put 意图（`active_wheel_put_intents`）与当轮候选分配按原消费层处理，不叠扣。
   - Wheel 分支仍仅由符合条件的前序指派形成；分支/推荐不产生持久预留，不新增意图创建或冻结，不因单笔未确认指派冻结全账户。
   - 数据有效时按扣除全部预留后的可用额评估；数据异常按实际影响隔离（遵循 L003：未知不当零，外币已知负缺口缺有效汇率立即阻断，非本币正余额缺有效汇率可跳过并在剩余已知池足够覆盖单张时继续可用）。
   - **已知无 Put 占用 = `0.0`**，严格区别于**未知/不可用 = `None`**。
   - **十进制精确整张边界**：合约单张担保与整张可卖手数采用 `Decimal` 精确计算（沿用既有乘数合法性检查；如 `strike=2.20, multiplier=100` -> `220.00`，`free=220` 时精确可卖 `1` 张，不因 IEEE-754 `2.20 * 100 = 220.00000000000003` 少算）。

3. **指派扣款独立预留生命周期与快照一致性**
   - Short Put 指派成交后，从“未平仓/待归属 Put 担保”无重叠转为**独立指派扣款确认预留**；按实际指派本金（多 lot 场景按分配后的单事件交割金额，无重复计算）+ 同币种已知实际费用（不重复扣）；费用未知时仅预留本金并显式标记 `fee_status = "unknown"`（不瞎猜费用、不冻结全户）。
   - 不污染股票集中度（`stocks_by_symbol` / `portfolio_assignment_scenario` 资产估值仍基于真实持仓与现金总额），不篡改券商现金原始值。
   - 守恒覆盖：部分指派、全部指派、正常买平（不进指派预留）、到期未指派（不进指派预留）、撤销（`void`）、更正（`adjust`/金额或费用补录更新与恢复出口）、并发读写、重复/重放、旧快照、失败与恢复。明确说明“若券商余额已先扣款而人工尚未确认，期间会出现保守性的暂时重复压低”。
   - 自动流程仅做**只读取证**（采集只读余额/流水/持仓证据供人工核对），由**人工明确核销**释放预留；支持**撤销（undo 恢复预留）**、冲突恢复（补费/更正后恢复待确认再核销）、幂等 `operation_id`、发送人/渠道权限校验、以及绑定所见状态版本与有效期的防过期校验。
   - **禁止自动释放指派预留**：超时、缓存无变化、单笔同额流水均不能自动释放指派预留。
   - **历史首次核对与后续补录**：仅**成功持久化的首次初始化基线**可授予历史豁免；首次初始化按近期窗口与存疑项集中进入待确认队列，历史已过窗口且证据完整的旧指派纳入初始基线摘要豁免；初始化完成后，任何**后续补录的历史指派均不得按旧交易日期豁免**，必须进入待确认预留。
   - **只读查询边界**：只读查询绝不创建或写入预留库，同时也绝不漏算账本中尚未落盘的新指派预留；在无持久基线时，只读路径采取保守策略（暂计全部未能证明已豁免的有效指派并标明待初始化，绝不自行按年龄豁免）。
   - **一致性核验**：
     - 日报（`daily_decision_brief_service.py`）禁止用旧现金快照搭配刷新后的新持仓快照，且必须核验当前独立预留（指派预留、提现预留）与账本状态版本一致；
     - 实时查询（`cash_headroom_query.py`）、候选扫描（`sell_put_cash.py` / `prepared_*`）、Wheel 写意图前（`wheel_commands.py`）均需核验当前现金快照、提现预留、指派预留与账本快照的一致性，失配时 fail closed。

4. **OM Bot 独立指派通知与独立提现强刷机制**
   - **OM Bot 独立指派确认通知**：
     - 同 `(account, currency)` 合并成一张确认通知/卡片；
     - 支持**选择性核销**：只确认用户选中的记录，未选中的记录继续保留预留；支持撤销恢复；支持已确认后补费/更正冲突的可恢复通知与恢复出口；
     - 提醒节律：① 首次发现提醒；② 关键证据变化（本金/费用/合约/流水证据指纹变化或冲突需复核）提醒；③ 超过预计交收日提醒**一次**（优先交割清算日，缺省按股票交割日与原市场交收规则：US T+1、HK T+2）；④ 之后每周汇总提醒；⑤ 该批次/卡片内全部记录确认后，**更新原卡片**为已全部确认并停止后续提醒；
     - 严格区分业务确认、提醒计划、实际投递回执（`sent`/`failed`/`unknown`）与原卡 `PATCH` 恢复，确保全部核销后即使无 `pending` 记录，失败的原卡更新仍可在既有周期入口中独立恢复；
     - 复用现有通知投递（`feishu_bot` / `feishu_notification` / `notification_delivery_route`）、发送人授权（`check_sender_allowed` / `enforce_trade_write_allowed`）与幂等去重能力；全量离线测试，不产生任何真实外发推送。
   - **提现预留与指派预留严格分开**：
     - 保持 PM 出金记录与富途 `OUT` 流水双向唯一匹配；
     - 自动解除前必须**强制刷新余额（`refresh_cache=True`）**、校验余额与有符号 `pending_asset` 有效、且事务保存成功才解除；强刷或保存失败继续保留预留；
     - 冲突仍走人工订正（`om withdrawals correct`），人工 `settle` 同样必须使用 `refresh_cache=True` 强刷余额，禁止使用旧缓存；
     - 文档与提示如实说明：强刷仅降低本地旧缓存滞后风险，**不构成银行入账证明**；目前无生产提现样本，不夸大覆盖结论。

5. **隔离反例测试与验收要求**
   - 覆盖全部 11 类隔离反例（仅使用合成离线测试数据，禁止使用真实生产数据），并运行项目要求检查（`make lint`、`pytest`、`make cli-smoke`），如实报告测试/模拟边界、遗留风险及 `LESSONS.md` 收录判断。

---

## 2. 非目标与硬约束（Non-Goals）

- 不改动 Longbridge 账户的资金模型、接口、提现逻辑或指派预留路径。
- 不做 `#1626` CLI 重构、不做 `#1625` 泛重构，不修改无关模块或清理无关历史债务。
- 不修改现有汇率源、汇率有效期、展示/容量用途区分、或 `cross_currency_fx_haircut_pct` 折扣政策。
- 不新增 Wheel 隐式冻结、不新增 Wheel 自动意图创建，不改动 Wheel 分支引导条件。
- 不修改期权账本权威事件语义（`trade_events` / `assigned_stock_events` 不因人工确认扣款而被改写）。
- 不执行任何真实 OpenD/PM/飞书网络推送、不修改线上配置或定时任务、不执行 git commit/push/PR。

---

## 3. 未决重大取舍与三备选对比

> 已由用户确认的业务规则不重选；以下三项为实现层架构取舍，均给出 3 个实质差异方案及推荐项。

### 决策 A：指派扣款预留状态的持久化归属

| 备选方案 | 架构方式 | 优点 | 缺点 / 风险 |
|---|---|---|---|
| **A1（推荐）**：独立共享技术状态 SQLite（`output_shared/state/assignment_cash_reserves.sqlite3`） | 参照 `withdrawal_reserves.sqlite3`，以纯领域状态机 `domain/domain/assignment_cash_reserve.py` + 应用服务 `src/application/assignment_cash_reserve.py` 管理，US/HK 同逻辑账户共享；与 `option_positions.sqlite3` 解耦，通过只读账本投影驱动同步 | 1) 人工核销/撤销/通知节律不污染不可变交易账本，不触发绩效或决策快照重算；2) 支持 `BEGIN IMMEDIATE` 原子 CAS、幂等 `operation_id` 与只读模式 `mode=ro`；3) 与 `withdrawal_reserves` 模式一致，运维和回退成本最低 | 需在各实际消费点显式核验当前独立状态版本与账本水位（第 4.6 节强制约束） |
| **A2**：在 `option_positions.sqlite3` 中新增指派确认表与触发器 | 直接将人工扣款确认与通知状态写入期权交易账本主库 | 与账本同库单事务读取 | 1) 将运营核销/提醒状态耦合进不可变交易账本，改动触发器、决策投影与 shadow 校验面过大；2) 每次提醒或核销都搅动账本锁竞争与 mtime |
| **A3**：按账户存 JSON 状态文件（`output_accounts/<acct>/state/assignment_reserves.json`） | 无 SQLite，直接原子写 JSON | 实现简单、无表结构 | 1) US/HK 并行 tick 与 Bot 回调同时写入易丢失更新或产生竞态；2) 缺乏统一跨动作事务与操作幂等锁 |

**推荐**：**A1**。

### 决策 B：原币现金明细与展示币种聚合项（`fund_assets` / `pending_asset`）的内部数据模型

| 备选方案 | 架构方式 | 优点 | 缺点 / 风险 |
|---|---|---|---|
| **B1（推荐）**：双层显式结构 + 兼容投影 | 在 `portfolio_context` 新增 `cash_native_by_currency`（纯原币 `cn_cash`/`hk_cash`/`us_cash`）与 `cash_aggregate_by_display_currency`（按展示币种记录 `fund_assets` 与有符号 `pending_asset`），保留 `cash_gross_by_currency`、`cash_by_currency`、`cash_components_by_currency` 兼容；`compute_sell_put_effective_cash` 与 `project_cash_occupancy` 显式接收可选 `aggregate_cash_by_currency` | 1) 领域层彻底杜绝将展示币种聚合项误当成原币明细；2) 单币种异常隔离（含 `CNY` 隔离）绝不借用正聚合项，负聚合净额仍按 L003 经汇率 fail-closed 扣减；3) 经济汇总只折算一次，零重复换算；4) 公共接口兼容 | 需同步维护兼容视图、快照与既有单测一致性 |
| **B2**：继续把 `fund_assets` 与 `pending_asset` 混入 `cash_by_currency[display_ccy]`，仅在渲染层拆分展示 | 保持 `risk_capacity.py` 不变，在 renderer/query 里靠 `cash_components_by_currency` 反拆 | 改动行数最少 | 单币种异常隔离评估 `CNY` 时会把 `CNH` 口径下的外币货基/在途误当原生 `CNY` 现金借用，导致语义归属漂移 |
| **B3**：彻底废弃 `cash_by_currency`，全面升级所有下游到 `v2` 资金契约 | 移除 `cash_by_currency`，重写所有调用方和测试 | 新契约最干净 | 违反“保留公共接口兼容”与“仅修资金路径、不做泛重构” |

**推荐**：**B1**。

### 决策 C：OM Bot 独立指派确认通知与交互闭环方式

| 备选方案 | 架构方式 | 优点 | 缺点 / 风险 |
|---|---|---|---|
| **C1（推荐）**：复用现有飞书 Bot / Inbound Control / 通知路由体系，补齐最小卡片更新与双入口确认 | 1) 纯领域通知计划器 `domain/domain/assignment_cash_notification.py` + 应用编排 `src/application/assignment_cash_notification.py` 负责按 `(account, currency)` 合批、节律判定与投递/PATCH 恢复；2) 在 `feishu_bot.py` 与 `plugins/feishu-channel/src/om_feishu_channel/bot.py` 补齐最小 `patch_message`，在 `inbound/feishu.py` / `feishu_ws_client.py` / `ws_client.py` 补齐 `card.action.trigger` 回调并复用 `check_sender_allowed`；3) 在 Bot 控制命令层支持 `/assignment-reserve` 两阶段预览/确认、撤销与冲突恢复；两条入口共用同一服务端预览/卡片版本校验与确认服务 | 1) 完整满足独立通知、同账户同币种合并、选择性确认、撤销、全部确认更新原卡停止；2) 复用既有授权、通道路由、投递适配器与离线测试模式；3) 无交互回调渠道亦可通过命令闭环 | 需严格验证飞书插件契约兼容与投递/PATCH 故障恢复 |
| **C2**：将待确认指派拼入每日决策简报（Daily Brief）并靠纯文本回复确认 | 复用 `daily_decision_brief_renderer.py` | 无需新通知卡片 | 违反“OM Bot 独立通知”和“全部确认更新原卡停止” |
| **C3**：单独新建 HTTP Webhook 服务与独立提醒守护进程 | 自建 HTTP server + 独立 daemon | 独立部署 | 过度设计，重复造权限、去重与投递轮子 |

**推荐**：**C1**。

---

## 4. 模块化详细设计与契约边界

> 每个模块独立完成一件事，业务校验在模块内完成，Agent/CLI 仅组合；保持 `domain.domain` 零依赖 `src.*`，`scripts/generate_dependency_graph.py --check` 零循环、零越界。

### 4.1 账户配置决定券商（资金路径统一入口）

- **归属模块**：`src/application/account_config.py`
- **新增纯函数**：`resolve_funds_account_broker(config: Mapping[str, Any] | None, *, account: str | None, requested_broker: str | None = None, allow_market_token: bool = False) -> tuple[str, str | None]`
  - 返回 `(resolved_broker, requested_market_or_none)`。
  - **规则**：
    1. 存在 `account` 且配置可解析时，以 `resolve_account_broker(config, account=account)` 为权威券商（`futu` -> `"富途"`，`longbridge` -> `"长桥"`）；同时沿用既有单物理账户约束（`resolve_futu_account_ids` / `resolve_account_longbridge_settings`）。
    2. 市场代码集合 `_MARKET_TOKENS = {"us", "hk"}`：
       - 若 `requested_broker` 归一化后属于市场代码：
         - 仅当 `allow_market_token=True`（来自历史兼容参数 `market`）时，将其记录为 `requested_market`，**绝不**作为 `broker` 传给 `build_option_positions_context`，而是改用配置决定的权威券商；
         - 当 `allow_market_token=False`（来自显式 `broker` 参数）时，直接抛出 `ValueError("broker cannot be a market code")` 拒绝。
       - 若 `requested_broker` 为明确券商名（非空、非市场代码）：
         - 归一化后必须与账户配置券商一致；冲突（如 Futu 账户传 `"长桥"`/`"longbridge"`，或 Longbridge 账户显式传 `"富途"`/`"futu"`，或未知券商名）立即抛出 `ValueError("account_broker_conflict: ...")` 拒绝。
    3. 历史兼容默认参数处理：将 `query_sell_put_cash(..., market: str | None = None)` 与 `scheduler_ops.py` 的 `--market`/`--broker` 默认值改为 `None`（未显式传入时按账户配置解析，保留 `test_broker_cash_headroom.py` 等既有调用兼容；若用户显式传入冲突券商则拒绝）。
    4. 无配置兜底（仅当 `account` 与 `config` 均为空的纯单测兜底，绝不覆盖运行时冲突）：若 `requested_broker` 非市场码则归一化返回，否则 `"富途"`。
- **接入资金路径调用点**（仅资金路径，不做 `#1626` / `#1625`）：
  - `src/application/cash_headroom_query.py::query_sell_put_cash`
  - `src/interfaces/cli/scheduler_ops.py`（`sell-put-cash`）
  - `src/application/agent_tools/materialization_impl.py::query_cash_headroom_tool`、`get_portfolio_context_tool`
  - `src/application/cash_summary_footer.py::build_cash_summary_footer`
  - `src/application/pipeline_context.py::load_portfolio_context`、`load_option_positions_context`

### 4.2 Futu 资金模型：原币现金含负 + 货基汇总 + 有效有符号 `pending_asset` 净额

- **归属模块**：
  - `src/application/futu_portfolio_context.py`
  - `src/application/withdrawal_reserve.py`
  - `domain/domain/risk_capacity.py`
  - `domain/domain/cash_occupancy.py`
  - `src/application/portfolio_context_service.py`
  - `src/application/runtime_portfolio_snapshot.py`

- **提取与校验契约（仅 Futu，长桥不动）**：
  1. `_extract_cash_components(row, base_currency=...)`：
     - **原币现金（`native_components`）**：仅提取 `_FUTU_CASH_FIELDS_BY_CCY`（`hk_cash` / `us_cash` / `cn_cash` 等，正/零/负均合法；不支持币种非零记 `unsupported_cash_currency_nonzero` fail closed；非法值记 `value_invalid` fail closed）。
     - **聚合基金（`fund_assets`）**：沿用 `_FUTU_FUND_ASSET_FIELDS` 别名冲突检查，按行展示币种（`row_currency`，`CNH`/`RMB` -> `CNY`）写入 `cash_aggregate_by_display_currency[disp_ccy]["fund_assets"]`，**不写入 `cash_native_by_currency`**。
     - **有符号在途净额（`pending_asset`）**：
       - `withdrawal_reserve.py::pending_cash_component(balance_rows)` **接受正、零、负有限数值**（移除 `pending < 0` 拒绝），拒绝 `bool`/缺失/`None`/`NaN`/`Inf`/非法币种（fail closed 为 `pending_asset_unavailable`，绝不补 0）。
       - 写入 `cash_aggregate_by_display_currency[disp_ccy]["pending_asset"]`（计一次），计算精确聚合净额 `cash_aggregate_total_by_display_currency[disp_ccy] = Decimal(fund_assets) + Decimal(pending_asset)`。
     - **字段分层与向后兼容**：
       - `cash_native_by_currency`: 纯原币现金（含负，不含 `fund_assets`/`pending_asset`）；
       - `cash_aggregate_by_display_currency`: `{disp_ccy: {"fund_assets": ..., "pending_asset": ...}}`；
       - `cash_aggregate_total_by_display_currency`: `{disp_ccy: net_aggregate}`；
       - `cash_display_currency`: 聚合展示币种；
       - `cash_gross_by_currency`: 兼容总现金视图（原币 + 展示币种聚合净额，用于旧消费者和资产估值兼容）；
       - `cash_by_currency`: `cash_gross_by_currency` 扣减 `withdrawal_reserve`（保持旧调用方与快照读取兼容，新消费路径显式按原币净现金 + 聚合净额双层读取，**绝不把兼容字段再叠算一次**）；
       - `cash_components_by_currency` 保留明细供审计，`cash_source = "futu_cash_with_pending_and_withdrawals"`，不叠加旧逐笔在途/货基补计。
       - 确认 `src/application/futu_resource_observation.py::_ceiling` 兼容新字段且不破坏既有单测。

- **四层核算与异常隔离（严格对齐 L003）**：
  1. **原币核算**：`cash_native_by_currency` 保留正/负原币现金；提现预扣按原币扣减；三类 Put 预留按合约原币计入：`confirmed`（未平仓）、`pending_reserved_cap`（待归属）、`assigned_reserved`（已指派待确认），三者按张互斥，`total_secured = confirmed + pending_reserved_cap + assigned_reserved`。
  2. **经济汇总（折 CNY）**：`sum_by_currency_to_cny(cash_native_by_currency) + sum_by_currency_to_cny(cash_aggregate_total_by_display_currency)`（每个组成只计一次，避免重复换算）；再扣提现预扣（折 CNY）与总 Put 预留（折 CNY）得 `option_opening_available_cny`。任一非零币种缺有效汇率或存在担保/预留缺口时，完整 CNY 汇总为 `None`。
  3. **目标市场实际容量（`compute_sell_put_effective_cash`）**：
     - 新增可选参数 `aggregate_cash_by_currency: Mapping[str, Any] | None = None`（默认 `None` 保持所有旧单测兼容）：
       - 传入时，`cash_by_currency` 仅含原币扣提现后净现金（不含聚合项），`aggregate_cash_by_currency` 仅含展示币种聚合净额（`fund_assets + pending_asset`）：
         - **无异常隔离（`blocked_currencies` 为空）**：原币净额与聚合净额各计一次；`disp_ccy == native` 按 100% 计入，`disp_ccy != native` 经 `capacity` 汇率（及显式 `cross_currency_fx_haircut_pct`，仅折扣正余额，负净额绝不缩减、缺汇率立即阻断；正余额缺汇率可跳过并在剩余已知池足够覆盖单张时可用）。
         - **有异常隔离（`blocked_currencies` 非空，单币种隔离）**：本币受阻直接失败；**所有**非本币正余额与**所有**正聚合净额（即使 `disp_ccy == native`）严禁借用；受污染币种已知赤字立即 fail-closed；未污染他币种已知赤字与**负聚合净额**必须全额扣减（非本币经汇率扣减，缺汇率立即 fail-closed）。
  4. **十进制精确整张边界**：
     - 在 `domain/domain/risk_capacity.py` 新增：
       - `exact_put_contract_requirement(strike: Any, multiplier: Any) -> Decimal | None`（沿用 `require_option_multiplier` 合法性检查，返回 `Decimal(str(strike)) * Decimal(mult)`）；
       - `exact_whole_contracts_affordable(cash_free: Any, unit_required: Any) -> int`（`Decimal` 精确整除 `int(free_dec // req_dec)`，仅当 `free_dec >= req_dec > 0`）。
     - 统一接入 `compute_sell_put_effective_cash`（同币种加减采用 `Decimal`）、`compute_sell_put_cash_capacity`、`_cash_claim_reservation`、`compute_short_put_cash_secured`、`strategy_core.py::calculate_capacity`、`sell_put_cash.py`。
  5. **已知无 Put 占用（`0.0`）与未知占用（`None`）区分**：
     - `cash_headroom_query.py`：`cash_secured_reliable` 为真且无 Put 时，`cash_secured_total_usd = float(total_by_ccy_norm.get("USD", 0.0))`、`cash_secured_used_cny = 0.0`，`cash_free_usd` 正确计算；不可靠/受阻/账本异常时均为 `None`。
     - `cash_occupancy.py` 与 `daily_decision_brief_service.py` 保持同等区分，并在 `by_currency` 暴露 `assigned_reserved`（已知无占用时 `0.0`，不可用时 `None`）。

### 4.3 独立指派扣款确认预留模块（状态机、守恒、版本绑定与冲突恢复）

- **纯领域模块**：`domain/domain/assignment_cash_reserve.py`（全 `Decimal`、无 I/O）
  - **数据对象（按 `assignment_event_id` 索引）**：
    - `assignment_event_id`, `account`, `binding` (`futu:<trd_env>:<physical_account_id>`), `symbol`, `currency` (`CNY`/`HKD`/`USD`), `origin_market` (`US`/`HK`), `target_lot_id`, `expiration_ymd`, `strike`, `multiplier`, `contracts`;
    - `principal`: `Decimal` 字符串——严格使用该单事件已分配的 `stock_settlement`（`shares * price`，遵守 `lifecycle.py` 多 lot 分摊结果，绝不重复叠算全单交割额）；若历史兼容事件缺 `stock_settlement` 则回退 `contracts * multiplier * strike`；若 `stock_settlement` 与 Short Put 买股交割事实矛盾（如方向为 `sell`、负数量、非法价格、币种与合约币种冲突）-> 标记 `status = "conflict"`, `conflict_kind = "ledger_fact_contradiction"`。
    - `known_fee`: `Decimal` 字符串——仅汇总该事件同币种、有明确来源（`fee_provenance` / `fee_fact_for_event` / `stock_settlement` 费用）的已知实际费用，按来源去重（期权腿费用与正股交割费用分开去重计一次，绝不重复扣同一笔费用）；若费用缺失、无来源或为异币种未折算 -> `known_fee = "0.00"`、`fee_status = "unknown"`（仅预留本金并标记未知，不猜费用、不阻断账户）。
    - `reserved_amount`: `Decimal(principal) + Decimal(known_fee)`；
    - **预计交收日 `expected_settlement_date`**（对齐 `docs/OPTION_CLOSE_REALTIME_DESIGN.md:142–144, 190–192`）：
      1. 优先使用 `stock_settlement.clearing_date`（合法 ISO 日期，`expected_settlement_source = "clearing_date"`）；
      2. 缺失时，以股票交割交易日（优先 `stock_settlement.event_time_ms` / `trade_time_ms`，回退 `event_time_ms` 在原市场时区下的自然日）按原市场日历（`scheduled_market_day_status`）推算：**US 按 `T+1` 交易日，HK 按 `T+2` 交易日**（`expected_settlement_source = "market_calendar_t1"` / `"market_calendar_t2"`）；
      3. 若日历/时间依据不足 -> `expected_settlement_date = None`、`expected_settlement_source = "unavailable"`，继续保留预留但**不触发逾期误报**；
      4. `expected_settlement_date` 仅用于唯一逾期提醒与首次近期窗口判定，**永不触发自动释放**。
    - `evidence_fingerprint`: 涵盖 `(contracts, principal, known_fee, fee_status, currency, stock_settlement_summary, broker_evidence_summary)` 的 canonical SHA-256；
    - **防重放/防跨轮状态版本**：
      - `state_version: int`（初始为 `1`，每次状态迁移、证据变更、确认、撤销、进入冲突或恢复均严格 `+1`）；
      - `confirmation_round_id: str | None`（每次人工确认生成唯一轮次 ID，撤销时清空并在审计历史留存）。
    - **状态集合与完整闭环**：
      - `"pending"`：生效中，计入该币种 `reserved_by_currency`；
      - `"confirmed"`：人工明确核销已扣款，不再计入 `reserved_by_currency`（保留 `confirmed_snapshot`, `confirmed_at_ms`, `confirmed_by`, `confirmation_operation_id`, `confirmation_round_id`, `confirmed_evidence_fingerprint`, `confirmation_note`）；
      - `"voided"`：原指派事件被权威 `void` 撤销，自动退出预留（守恒：原 lot 恢复 open 或 pending 时自动回前两桶）；
      - `"historical_exempt"`：仅由**已持久化的首次初始化基线**授予，不计入 `reserved_by_currency`，可人工恢复为 `"pending"`；
      - `"conflict"`（带 `conflict_kind` 区分两类）：
        - `conflict_kind = "post_confirm_fact_change"`（可恢复冲突）：已核销记录的权威账本事实发生合法且完整的变更（例如 `writer_trade_events.py` 对同一事件补齐实际手续费，或合法更正本金/张数），保留 `confirmed_snapshot` 与 `proposed_snapshot`，**仅隔离该币种**（不冻结无冲突币种），并进入通知队列供人工查看新旧差异后执行 **`recover_to_pending`** 恢复为 `"pending"`（采用新去重后的本金+已知费用），随后正常人工核销；
        - `conflict_kind = "ledger_fact_contradiction"`（不可恢复矛盾）：账本事实本身自相矛盾（如方向错误、负数量、币种冲突），隔离该币种直到账本事实被修复；账本修复后下次 reconcile 自动迁移至 `"pending"`（未核销过）或 `"post_confirm_fact_change"`（曾核销过）。

  - **三桶按张互斥保证**：
    - `position_context.py` 继续沿用现有 `effective_contracts_open` 语义（未分配 `reserved` 已在 `contracts_open` 中，仅已分配 `pending_close` 补回，绝不把三个原始计数直接相加）核算 Bucket 1（未平仓）与 Bucket 2（待归属）；
    - 已写入权威 `assignment` 事件的合约已退出 Bucket 1 / Bucket 2，由本模块纳入 Bucket 3（已指派待确认预留）；
    - 正常买平（`close`/`buy_to_close`）、到期未指派（`expire_close`）与 Short Call 指派均不进入 Bucket 3；
    - 现有 `tests/test_cross_market_cash_occupancy.py` 在未接入未确认指派预留时保持向后兼容，另以相同数据证明人工确认前保守扣减、确认后复原。

  - **历史首次集中核对 vs 后续补录 vs 无基线只读保守策略（解决 Finding 02）**：
    - **仅已成功持久化的 `state["bootstrap"]`**（`completed_at_ms` 存在，默认近期窗口 14 自然日 / 预计交收日 7 自然日，可在历史核对文档说明并配置）才能授予 `historical_exempt`；
    - **无持久基线的只读路径（`persist=False` 且库不存在或 `bootstrap` 为空）**：
      - 绝不按事件年龄自行豁免任何活跃 Short Put 指派！
      - 所有未能证明已豁免的活跃 Short Put 指派在内存中均按 `pending` 计入 `reserved_by_currency`，同时在汇总中标明 `bootstrap_status = "uninitialized_conservative"`，且不创建或修改数据库文件；
    - **首次可写初始化（`persist=True` 且 `bootstrap` 为空）**：
      - 近期或存疑项（缺 `stock_settlement`、费用未知、冲突等）-> `"pending"`；
      - 更早且证据无存疑的历史已完成指派 -> `"historical_exempt"`，并将 `baseline_event_ids` 写入 `state["bootstrap"]`；
      - 若首次初始化落盘失败 -> 返回 `status = "unavailable"`（`assignment_reserve_storage_unavailable`），不产生任何豁免，后续只读继续保守全计；
    - **初始化持久化之后**：任何不在 `records` 中的新活跃指派事件，无论其 `event_time_ms` 多早（历史补录），一律进入 `"pending"`，永不按旧日期豁免。

  - **人工核销、撤销与冲突恢复（带时效与版本绑定，解决 Finding 03 & 04）**：
    - 所有人工变更（`confirm`、`undo`、`recover_to_pending`）均禁止仅凭裸 `event_id` 或临时现取哈希执行；必须绑定**有时效的服务端预览/活跃卡片记录**：
      - 卡片路径：绑定 `card_id`、`card_version`（卡片仍 `active` 且未失效）、`account`、`binding`、可选 `event_ids` 子集，以及每条记录在渲染卡片时锁定的 `(state_version, evidence_fingerprint, confirmation_round_id)`；
      - 命令路径（`/assignment-reserve`）：强制两阶段 **预览 -> 确认**（复用 `InboundOperationStore` 签名与 TTL，绑定 `channel`、`sender_id`、`conversation_id`、`account`、`binding`、`expires_at_ms`、目标动作、以及用户实际看到时的每条 `(state_version, evidence_fingerprint, confirmation_round_id)`）；
    - 写入事务内（`BEGIN IMMEDIATE`）严格复核：
      1. 发送人权限与账户/物理绑定一致；
      2. 预览未过期 / 卡片仍处于当前有效版本；
      3. 每条选中记录的当前 `status`、`state_version`、`evidence_fingerprint`（以及 `undo` 时的 `confirmation_round_id`）与用户所见完全匹配（因此“确认 -> 撤销 -> 另一人再点旧卡”或“旧撤销作用于新确认轮次”或“预览后补齐费用”均因 `state_version` / `confirmation_round_id` / `evidence_fingerprint` 失配而被拒绝！）；
      4. `operation_id` 幂等：同 `(operation_id, canonical_request)` 直接返回已保存回执，同 `operation_id` 不同请求报错拒绝；
      5. 选择性核销仅改变选中 `event_ids`，同账户同币种未选中记录严格保持 `"pending"` 继续预留。

  - **账本水位防陈旧写入与并发守恒（解决 Finding 01 & R1）**：
    - `assignment_cash_reserves.sqlite3` 持久化 `ledger_watermark = {"source_generation": int, "decision_input_generation": int, "decision_state_fingerprint": str}` 与独立库自增 `generation: int`；其中 `source_generation`、`decision_input_generation`、`trade_events` 与 `decision_state_fingerprint` **必须取自同一次持锁可信账本观测**（`with_sqlite_repo_writer_lock` 同事务只读快照），确保代数与事件严格同源；`source_generation` 复用 `position_projection_source_state.source_generation`（在 `trade_events` INSERT、原地 UPDATE `event_json` 如 `order_fee_migration.py` 补费、及 DELETE 时单调自增），`decision_input_generation` 复用该账户 `current_decision_input_generations.generation`；
    - **冲突判定严格按单笔权威事实**：全库其他账户或其他无关事件导致的 `source_generation` 增长仅推进水位，**绝不**触发任何单笔指派记录进入冲突；只有当该笔指派自身的权威财务事实发生变化（`new_evidence_fingerprint != confirmed_evidence_fingerprint`）时，才触发 `post_confirm_fact_change`；
    - 任何 `persist=True` 的 reconcile 写入在 `BEGIN IMMEDIATE` 内双校验：① `stored.generation == expected_generation`（防并发覆盖）；② `new.source_generation < stored.source_generation` 或 `new.decision_input_generation < stored.decision_input_generation` 时直接以 `stale_ledger_observation` 拒绝（拦截旧快照迟到）；当 `source_generation` 推进（含无新增成交的原地补费更新）直接允许推进；当两项代数均相等但 `decision_state_fingerprint` 变化（如 Inbox 侧车证据变化）时，写前向当前可信账本快照重验该指纹确为最新现行快照才接受，否则以 `stale_ledger_observation` 拒绝；
    - 写入失败策略：新增/增额/撤销恢复保存失败 -> 返回 `status = "unavailable"`，绝不沿用较低旧预留。

- **应用层模块**：`src/application/assignment_cash_reserve.py`
  - 数据库路径：`<runtime_root>/output_shared/state/assignment_cash_reserves.sqlite3`（使用 `private_storage.connect_private_sqlite`，只读使用 `?mode=ro`）。
  - 严格隔离股票集中度与券商现金：绝不修改 `stocks_by_symbol`、`cash_gross_by_currency` 或 `portfolio_assignment_scenario.py` 的资产估值；仅在担保覆盖与可开仓容量层扣除 `assigned_reserved`。
  - 明确说明：若券商已先扣款而人工尚未核销，期间可能暂时保守重复压低可用担保额。

### 4.4 OM Bot 独立指派通知、原卡更新与故障恢复（解决 Finding 05）

- **纯领域模块**：`domain/domain/assignment_cash_notification.py`
- **应用编排模块**：`src/application/assignment_cash_notification.py`
- **持久化表结构（位于 `assignment_cash_reserves.sqlite3` 同库，保证与预留状态原子联动）**：
  1. `assignment_notification_cards`：
     - `card_id`, `account`, `currency`, `route_key`, `provider_message_id`, `card_version`, `bound_event_ids_json`, `card_state`（`sending` | `active` | `patch_pending` | `patch_unknown` | `completed` | `send_unknown`）, `last_rendered_fingerprint`, `desired_rendered_fingerprint`, `patch_attempt_count`, `next_patch_at_ms`, `updated_at_ms`。
  2. `assignment_notification_deliveries`：
     - `delivery_id`, `idempotency_key`, `group_key` (`account:currency`), `route_key`, `trigger_kind`（`initial` | `evidence_changed` | `overdue_once` | `weekly_summary`）, `week_bucket`（如 `2026-W52` 或自首次超期起的周序号，严格区分同一周重试与下一周新汇总）, `target_event_ids_json`, `batch_state_fingerprint`, `status`（`pending` | `send_started` | `sent` | `failed` | `unknown`）, `provider_message_id`, `attempt_count`, `next_attempt_at_ms`, `last_error`, `created_at_ms`, `updated_at_ms`。
  3. `assignment_action_previews`：
     - 服务端命令预览令牌（`preview_id`, `account`, `binding`, `action`, `channel`, `sender_id`, `conversation_id`, `targets_json`（含各条 `state_version`/`evidence_fingerprint`/`confirmation_round_id`）, `expires_at_ms`, `consumed_operation_id`）。

- **既有周期执行与恢复入口**：
  - 提供独立编排函数 `run_assignment_cash_notifications(*, cfg, account, trade_events, decision_state_fingerprint, runtime_root, send_fn=..., patch_fn=..., now=None)`，由既有周期通知/调度流（`tick_notification_flow.py` / `lifecycle_batch_dispatcher` 同级周期入口，配置启用通知时执行）调用；**只读查询绝不触发任何发送或卡片写入**。
- **提醒推进与投递回执状态机**（复用 `notification_delivery_adapter.py` / `notification_fanout.py` 的 `sent` / `failed` / `unknown` 语义）：
  1. **计划阶段**：仅针对处于 `"pending"` 或 `"conflict"`（`conflict_kind == "post_confirm_fact_change"`）的记录按 `(account, currency)` 聚合：
     - `initial`：存在尚未成功送达（`notified_at_ms is None`）的记录；
     - `evidence_changed`：存在 `last_notified_evidence_fingerprint != current.evidence_fingerprint` 或新进入 `post_confirm_fact_change` 冲突的记录；
     - `overdue_once`：存在 `expected_settlement_date is not None`、原市场当前日期 > `expected_settlement_date` 且 `overdue_notified_at_ms is None` 的记录；
     - `weekly_summary`：存在已超期且 `overdue_notified_at_ms is not None` 的未核销记录，且当前 `week_bucket` 晚于 `last_weekly_bucket` 且距上次提醒 ≥ 7 天。
  2. **投递推进与在途发送/更新版本对账（解决 Finding 05 & R2）**：
     - 仅当投递结果确认 **`sent`（含有效 `message_id`）**，才在事务内推进 `notified_at_ms`、`last_notified_evidence_fingerprint`、`overdue_notified_at_ms`、`last_weekly_bucket` / `last_weekly_summary_at_ms` 并保存 `provider_message_id` 与实际发出的 `last_rendered_fingerprint = sent_rendered_fingerprint`；
     - **在途发送回执对账（绝不无条件激活）**：`sent` 回执落库时在 `BEGIN IMMEDIATE` 事务内基于当前最新预留状态重新计算 `current_desired_rendered_fingerprint` 与是否全部终态：
       - 若 `sent_rendered_fingerprint == current_desired_rendered_fingerprint` 且仍有待处理项 -> 置 `card_state = "active"`；
       - 若发送在途期间另一入口已完成部分/全部核销、撤销或证据变化（`sent_rendered_fingerprint != current_desired_rendered_fingerprint`）-> 保存 `provider_message_id`，递增 `card_version` 作废旧按钮，写入 `desired_rendered_fingerprint = current_desired_rendered_fingerprint` 并置 **`card_state = "patch_pending"`**（事务后立即尝试一次补偿 `PATCH`，且即使当前 0 条 `pending` 也会被周期 `patch_pending` 扫描拾取直至完成！）；
     - 明确 **`failed`**（拒发/4xx/5xx 明确失败）：绝不置位提醒完成标记，按退避计划保留 `failed` 待重试（使用同一 `delivery_id` 与 `idempotency_key`），避免丢失唯一逾期提醒；
     - **`unknown`**（超时/无确切 `message_id`）：冻结为 `unknown`，**绝不盲发新卡**（防止重复发卡），等待同幂等键核实或人工处理。
  3. **核销/撤销与原卡 `PATCH` 恢复（无 `pending` 亦可恢复，且仅确认实际发出的版本）**：
     - 人工核销或撤销在提交 `BEGIN IMMEDIATE` 事务时，同步递增受影响卡片的 `card_version`（立即作废旧卡按钮版本），更新 `desired_rendered_fingerprint`，并将所有拥有 `provider_message_id` 的受影响卡片标记为 `card_state = "patch_pending"`；若某卡片绑定的全部 `event_ids` 均已终态（`confirmed` / `voided`），则同时停止该卡片对应记录的一切催办；
     - 事务提交后立即尝试一次 `patch_message(message_id=..., content=...)`（携带本次实际发出的 `patched_rendered_fingerprint`）：
       - `PATCH` 成功落库时在 `BEGIN IMMEDIATE` 内核对 `patched_rendered_fingerprint == current.desired_rendered_fingerprint`：仅当一致时才推进至 `card_state = "completed"`（若全部终态）或 `"active"`（若仍有待处理），并更新 `last_rendered_fingerprint`；若 `PATCH` 在途期间状态又被变更（指纹不一致），则更新 `last_rendered_fingerprint = patched_rendered_fingerprint` 并**保持 `card_state = "patch_pending"`** 继续补偿最新版本；
       - `PATCH` 明确失败 -> 保留 `card_state = "patch_pending"` + `next_patch_at_ms`；
       - `PATCH` 超时/未知 -> 标记 `card_state = "patch_unknown"` + 退避重试（对同一 `message_id` 幂等覆盖同一目标卡内容，收敛至最终一致）；
     - 每次周期调用 `run_assignment_cash_notifications` **首先独立扫描 `assignment_notification_cards WHERE card_state IN ('patch_pending', 'patch_unknown')`** 并执行补偿 `PATCH`——**不依赖任何 `pending` 预留记录存在**！因此即使最后一笔指派已核销（当前 0 条 `pending`）且首次 `PATCH` 失败、或在途发送后才拿到 `message_id`、或进程重启，下一周期仍保证完成原卡更新。

- **飞书通道与 Bot 命令最小复用**：
  - `src/infrastructure/feishu_bot.py` & `plugins/feishu-channel/src/om_feishu_channel/bot.py`：新增最小 `patch_message`（`PATCH /open-apis/im/v1/messages/{message_id}`，复用 `with_tenant_token_retry` 与本地字节预算检查）。
  - `src/application/inbound/feishu.py` & `src/infrastructure/feishu_ws_client.py` & `plugins/feishu-channel/src/om_feishu_channel/ws_client.py`：支持规范化 `card.action.trigger` 回调，复用 `check_sender_allowed` 与 `enforce_trade_write_allowed`。
  - `src/application/bot/control/command_parser.py`、`capability_catalog.py`、`inbound_service.py`：新增 `/assignment-reserve`（`list`、`preview-confirm`、`preview-undo`、`preview-recover` 及复用 `/confirm` / `/cancel`），全部走两阶段预览与 `InboundOperationStore` 授权审计。

### 4.5 提现预留强制刷新（与指派严格分离）

- `src/application/futu_portfolio_context.py::fetch_futu_portfolio_context`：
  - `refresh_withdrawal_funds()` 改用 `refresh_cache=True` 强制刷新余额，并校验单账户行、有符号 `pending_asset` 与 `cash_balance_reliable is True`；
  - 仅在双向唯一 `OUT` 匹配 + 强刷核验通过 + SQLite 事务提交成功后自动解除；强刷失败保留 `matched` 预扣并标记 `withdrawal_funds_unavailable`；仅释放保存失败按既有安全保守降级保留原较高预扣。
- `src/application/withdrawal_correction.py::correction`：
  - 人工 `settle` 同样使用 `refresh_cache=True` 强刷余额，禁止使用旧缓存。
- `docs/WITHDRAWAL_RESERVES.md`：
  - 更新强刷规则与有符号在途口径，明确写清“强刷不等于银行入账证明、当前无生产提现样本、不夸大自动化边界”。

### 4.6 全消费链路快照与独立预留一致性核验（解决 Finding 01）

| 消费入口 | 必须核验的实时一致事实 | 失配处理 |
|---|---|---|
| **日报**（`daily_decision_brief_service.py`） | 1) 禁止 `_brief_position_context` 用新账本持仓配旧现金；2) 核对当前账本 `decision_state_fingerprint` == 冻结 `option_positions_context.decision_state_fingerprint`；3) 以 `mode=ro` 重读当前 `assignment_cash_reserves.sqlite3`（并用当前账本事件在内存中校验）与 `withdrawal_reserves.sqlite3`，核对二者当前 `binding` 与 `state_fingerprint` == 冻结 `portfolio_context` 内对应指纹 | 任一失配 -> `option_opening_available` / `cash_occupancy` 置不可用，`reason = "cash_position_snapshot_mismatch"`，写入 `data_gaps` |
| **实时查询**（`cash_headroom_query.py`） | 读取账本快照、只读计算 `assignment_cash_reserve`、加载 `portfolio_context` 后，末端再次以 `mode=ro` 重读账本 `decision_state_fingerprint`、`assignment_cash_reserves.sqlite3` 与 `withdrawal_reserves.sqlite3`，核对物理 `binding`、两项预留 `state_fingerprint` 与账本指纹全链路未漂移 | 任一漂移 -> `assessment.status = "unable"`，reason 含 `cash_position_snapshot_mismatch` |
| **候选扫描**（`sell_put_cash.py` / `sell_put_steps.py` / `prepared_*` / `runtime_portfolio_snapshot.py`） | 绑定 `assignment_cash_reserve`（含 `state_fingerprint`、`binding`、`ledger_decision_fingerprint`）、`withdrawal_reserve` 与 `reserve_runtime_root` 到 `portfolio_context` / `cash_snapshot_evidence` / `broker_cash` section；真实扫描入口（`prepared_portfolio_context` / `pipeline_context` / `sell_put_steps`）显式传递当前运行根目录并与冻结 `reserve_runtime_root` 比对一致（防异目录历史快照冒充实时容量），在 `sell_put_cash_context_unavailable_reason` 校验两项预留可用、绑定匹配、账本指纹匹配，并以 `mode=ro` 核对当前两份独立预留库 `state_fingerprint` 未变化 | 任一失配或不可用 -> fail closed，不产出可开仓手数 |
| **Wheel 写意图前**（`wheel_capacity.py` / `wheel_commands.py`） | **两阶段无窗口校验**：Phase 1（账本锁外）执行外部 PM `verify_current_withdrawals`（零账本锁阻塞）；**Phase 2（最终账本 `BEGIN IMMEDIATE` 写事务内，紧邻 `append_wheel_event_once` 之前）**执行纯本地 `mode=ro` SQLite 重验：① 重读 `assignment_cash_reserves.sqlite3` 并用锁内当前 `trade_events` 校验 `binding`、`status == "available"` 与 `state_fingerprint`；② 重读 `withdrawal_reserves.sqlite3` 校验 `binding`、`status == "available"` 与 `state_fingerprint`；同时保留已有账本 `decision_state_fingerprint` 与 `capacity_identity_hash` 重验 | 任一在 Phase 1 与 Phase 2 之间发生变化（如撤销指派核销或恢复提现预扣）-> 立即中止写入并抛出 `ValueError("...; repreview required")` |

---

## 5. 实施顺序（2 个相互依赖的本地验证切片，合并验收、不单独上线）

1. **切片 1：资金口径、券商权威、十进制精度、零/未知区分、提现强刷与基础一致性门禁**
   - 范围：4.1（账户配置决定券商）、4.2（Futu 双层资金模型、有符号 `pending_asset`、`Decimal` 精确整张、已知无占用 `0.0` vs `None`）、4.5（提现强刷 `refresh_cache=True`）、日报禁止旧现金配新持仓。
   - 验证：运行既有相关测试 + 切片 1 反例测试（CE-01、CE-02、CE-07、CE-08、CE-09、CE-10、CE-11）。
2. **切片 2：独立指派扣款预留、三桶按张互斥、全链路实时状态核验、OM Bot 独立通知与恢复、文档**
   - 范围：4.3（`assignment_cash_reserve` 领域与服务、无基线只读保守策略、版本与轮次绑定、补费冲突恢复出口、HK T+2 / US T+1）、4.4（`assignment_cash_notification`、投递回执推进、无 pending 原卡 `PATCH` 恢复、飞书回调与 `/assignment-reserve` 两阶段命令）、4.6（全消费入口含 Wheel 锁内 Phase 2 重验）、配套文档与 `docs/DEPENDENCY_GRAPH.md` 更新。
   - **切片 1 门禁复验**：接入指派预留后，重新执行全部切片 1 测试与全量 11 类隔离反例测试 + `make lint` + `make cli-smoke` + `make test`。

---

## 6. 隔离反例验收矩阵与项目检查

| 编号 | 反例场景 | 关键断言 |
|---|---|---|
| CE-01 | 港美跨币共享资金不重复分配 | 同物理 Futu 账户 USD+HKD 共享池支持跨币种 Put，同轮多候选不超额复用同一笔资金；两物理账户/两券商绝不拼池；兼容字段不被重复叠加 |
| CE-02 | 混合正负 `pending_asset` 净额 | 正/零/负 `pending_asset` 均有效计入一次；`fund_assets` 与 `pending_asset` 不在 `cash_native_by_currency`；单币种隔离（含 CNY 隔离）拒借正聚合项，负聚合净额缺汇率 fail closed；非法/缺失 `pending_asset` 阻断 |
| CE-03 | 余额与持仓/独立预留错时与交错 | 1) 日报旧现金配新持仓拒用并记 `data_gap`；2) 账本未变但独立指派预留撤销（或提现恢复）-> 日报、查询、候选（绑定有效 runtime root）均检测当前独立预留指纹失配并 fail closed；3) Wheel Phase 1 外部核验与 Phase 2 账本写事务之间发生指派撤销或提现恢复 -> Phase 2 锁内重验拒绝写入；4) 补费前旧账本水位（较低 `source_generation`）迟到写入预留库被拒绝 |
| CE-04 | 部分/全部指派、守恒、历史基线与补费冲突恢复 | 1) 5 张 Put 部分指派 2 张 -> 3 未平仓 + 2 指派预留（合计 5）；全指派 5 张 -> 0 未平仓 + 5 指派预留；多 lot 分摊按单事件交割额计；正常买平与到期未指派 -> 0 指派预留；2) `void` 指派自动退出预留；3) 费用未知仅预留本金并标记 `unknown`；4) **串联真实离线原地补费写入（无新增成交，行号/笔数/最大交易时间不变、`source_generation` 推进）** -> 预留同步成功落库并进入 `post_confirm_fact_change` 冲突（仅隔离该币种），经通知与人工预览后 `recover_to_pending` 恢复待确认并重新核销，期权/正股费用不重复扣；5) 矛盾账本事实进入 `ledger_fact_contradiction` 隔离该币种，账本修复后自动恢复；6) **无持久基线只读**保守计提全部活跃指派（不按年龄豁免、不写盘），连续只读夹入历史补录与初始化落盘失败均不漏扣；持久初始化后新补录旧日期指派不豁免；7) 不污染股票集中度 |
| CE-05 | 合批选择性核销、撤销与状态版本防重放 | 1) 同账户同币种 3 笔合并一卡 -> 选 2 笔核销，未选 1 笔继续预留；2) **版本防重放**：操作员 A 核销后撤销，操作员 B 点击旧卡（财务哈希相同但 `state_version` 过期）-> 拒绝；旧撤销请求作用于新一轮确认（`confirmation_round_id` 不匹配）-> 拒绝；命令预览过期或预览后费用变化 -> 拒绝；3) 同 `operation_id` 幂等返回原回执；4) 确认最后一笔 -> 更新原卡为完成态并停止提醒 |
| CE-06 | 通知节律、HK T+2 / US T+1、投递失败与在途/无 pending 原卡 PATCH 恢复 | 1) 首次提醒、关键证据变化提醒、超预计交收日恰好一次提醒（覆盖 US T+1、HK T+2、节假日、显式 `clearing_date` 优先、日期缺失不误报逾期）、连续两周每周汇总（同周重试不与下周混淆）；2) 拒发/明确失败不提前置位逾期标记，下次重发成功；3) 发送超时 `unknown` 不盲发新卡；4) **最后一笔核销后 `PATCH` 首败且已无 `pending` 记录** -> 下一周期恢复扫描仍成功更新原卡至 `completed`；5) **在途发送期间经另一入口完成最后一笔核销**，随后延迟 `sent` 回执携带有效 `message_id` 到达 -> 保存消息 ID 并排入 `patch_pending`（绝不置 `active`），无 `pending` 时仍补偿更新原卡至 `completed`、旧操作失效且不再催办；以及 `PATCH` 在途被并发变更覆盖时仅确认所发版本并续跑最新 `PATCH`；6) 未授权发送人回调拒绝；7) 只读查询绝不触发发送或写库 |
| CE-07 | 提现流水先后与强刷 | PM 先到 / OUT 先到均正确匹配；自动解除与人工 `settle` 均验证 `get_account_balance(..., refresh_cache=True)`；强刷失败保持 `matched` 且容量不可用；仅释放落盘失败保守保留原较高预扣；冲突人工订正 |
| CE-08 | 账户与券商冲突、`market` 误传 | `market="us"`/`"hk"` 给 Futu 账户不漏算 `broker="富途"` 持仓；显式 `broker="us"` 或账户/券商冲突（如 Futu 账户传 `"长桥"`、Longbridge 账户显式传 `"富途"`）直接拒绝 |
| CE-09 | 无占用与未知区分 | 账本可信且无 Put -> `cash_secured_total_usd == 0.0`、`cash_secured_used_cny == 0.0`、`cash_free_usd == cash_avail_usd`；账本不可信/缺失/受阻 -> 全为 `None` |
| CE-10 | `2.20 × 100 = 220` 整张边界 | `strike=2.20, multiplier=100, free=220.0` -> `220.0`, `max_new_contracts=1`, `accepted=True`；`free=219.99` -> `0`, `False`；非法乘数沿用既有拒绝 |
| CE-11 | 长桥不回归 | `tests/test_broker_cash_headroom.py` 与既有 Longbridge 测试套件全部通过 |

**项目必跑检查**（使用项目隔离虚拟环境 `.venv/bin/python`）：
- `OM_PYTHON=... make lint`（`ruff check .` + `scripts/generate_dependency_graph.py --check`）
- 新增隔离反例测试套件 + 受影响回归测试套件
- `OM_PYTHON=... make cli-smoke`
- `OM_PYTHON=... make test`

---

## 7. 已知边界、开放项与遗留风险

1. **首次近期窗口默认值**：交接未规定具体天数，计划暂用 14 自然日（预计交收日 7 自然日）作为首次初始化近期窗口默认参数，在 `docs/ASSIGNMENT_CASH_RESERVES.md` 中明示并支持配置，不构成实现阻塞。
2. **强刷非入账证明 & 无生产提现样本**：OpenD `refresh_cache=True` 仅刷新本地缓存，不证明银行入账完成；无生产真实提现样本，不夸大覆盖率。
3. **指派暂时保守重复压低**：若券商在人工确认前已扣款，人工核销前会出现暂时保守重复压低，在查询、日报、卡片与文档中如实说明。
4. **对客文案与飞书真环境联调边界**：新提示与卡片文案按项目约定保留为本地待审草稿，正式启用前交用户确认；飞书发送、原卡 `PATCH` 与 `card.action.trigger` 在本轮仅以离线契约与替身验证，真实飞书联调留待另行授权。
5. **经验沉淀**：实施与最终复核结束后，基于真实证据决定是否新增 `LESSONS.md` 条目（不编造未发生的事故）。
