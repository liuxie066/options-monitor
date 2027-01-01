# 策略架构设计

本文只描述开仓策略专题边界与兼容契约。**全项目唯一的系统架构、代码分层、模块归属、统一调用规范与 R2.3 演进路线以 [ARCHITECTURE.md](ARCHITECTURE.md) 为准**，产品域与用户任务见 [PRODUCT_ARCHITECTURE.md](PRODUCT_ARCHITECTURE.md)；Cash-Secured Put (CSP) / Covered Call (CC) 的召回、数据、筛选、容量和排序细则只以 [candidate_strategy.md](candidate_strategy.md) 为准，Wheel 双向轮转合同以 [WHEEL_STRATEGY_PRD.md](WHEEL_STRATEGY_PRD.md) 为准；本文不平行定义项目架构，也不复制第二份策略参数。

## 策略范围

现行活跃开仓机会监控包含三类策略：

- CSP（Cash-Secured Put）
- CC（Covered Call）
- Wheel（双向轮转选约：Wheel Put / Wheel Call，按权威指派分支触发）

原 **Combo Yield（`sp_lc` / `cc_lp`）已退出活跃开仓扫描、配置与事后组合配对写入**，仅保留历史快照/台账只读回放与在途历史组合结案兼容（见下文「Combo Yield（已退役）」）。

开仓机会监控负责推荐“现在是否值得开仓”。持仓管理负责回答“已有仓位是否存在基础风险告警，或是否应该继续持有、提前止盈、移仓或关闭”，不在本文展开。两者共享行情、事件、持仓和成交证据，但策略判断不互相偷换。

## 命名与兼容

`insurance_underwriting` 是 CSP / CC 唯一的新开仓策略语义，不是整个开仓域的统一策略。新开仓配置不再接受 `return_first` 或 `short_vol`，也不再接受会改变正式排序的 `score_weights`。

历史 artifact 可为离线开仓研究解释 `return_first` / `short_vol`，但这些兼容语义不能重新进入当前开仓配置或扫描分支。Position Advice（内置 `position-advice`）不读取这些 thesis，止盈默认使用 `remaining_yield_capture.v4`（可显式回退至 `v3`），并与独立判定的 Put 下移 / CC 上滚共用同一插件边界。Combo Yield 开仓策略已退役，不定义组合级退出动作。

| Strategy Family | Opening Profile | Close / Position Profile | Status |
|---|---|---|---|
| CSP | `insurance_underwriting` | `remaining_yield_capture.v4`（`v3` 可回退）+ 独立 Put 向下移仓 | active |
| CC | `insurance_underwriting` | `remaining_yield_capture.v4`（`v3` 可回退）+ 独立 Call 上滚 | active |
| Wheel | `wheel`（按权威指派分支，见 [WHEEL_STRATEGY_PRD.md](WHEEL_STRATEGY_PRD.md)） | 现行持仓建议与基础风险告警 | active |
| Combo Yield | 原 `sp_lc` / `cc_lp` 组合收益（已退役） | 无组合级退出；历史在途 short 腿仅按现行策略独立评估 | **retired**（仅历史只读与结案兼容） |

## 通用流水线

每个开仓策略按同一组阶段执行：

1. 召回
   - 选择策略方向、DTE 窗口、strike 边界和基础可交易合约。
2. 硬筛
   - 去掉不满足策略底线的候选项。
3. 排序
   - 在通过硬筛的候选项里，推荐最适合开仓的一项或前 N 项。
4. 输出解释
   - 对拒绝项记录规则、指标值、阈值和回放字段。

硬筛是“能不能做”，排序是“最推荐哪个”。不能把排序分数当硬风险预算，也不能把解释字段升级成新约束。

## CSP

CSP 的核心目标是：在愿意以合适价格接货、但不主动追求接货的前提下，按 `mid` 挂限价等待，通过整个持有周期的净权利金收益参与投资布局。候选是等待机会，不是即时成交承诺。

架构上，应用层负责冻结 OpenD、账户和 ledger 事实，Candidate Engine 负责唯一的正式过滤与排序，输出账户/run 级不可变候选快照。现金担保、期限匹配 RV、财报日历和失败范围的规范见 [CSP / CC 候选策略合同](candidate_strategy.md#5-csp)。

## CC

CC 的核心目标是：在愿意以合适价格卖出正股、但不主动追求被叫走的前提下，按 `mid` 挂限价等待，用整个周期的净权利金增强持股收益。

架构上，所选券商的同一物理账户持仓与 SQLite short-call 锁定共同构成覆盖事实；富途使用 OpenD，长桥使用独立股票/现金适配器，缺少期权身份等必要证据时保留不可用。Candidate Engine 负责唯一的正式过滤与排序。成本底线、召回区间、当前市值收益口径、混合持股归属和收益接近时优先更高 strike 的规范见 [CSP / CC 候选策略合同](candidate_strategy.md#6-cc)。

## Combo Yield（已退役）

Combo Yield（含 `sp_lc` 与 `cc_lp` 两个变体）已退出活跃开仓扫描、候选快照写入与通知推荐面；开仓扫描仅保留普通 CSP、CC 与 Wheel 策略。历史 `combo_yield` 快照、台账重放与在途历史组合持仓仅维持只读回放与到期/平仓/行权结案兼容，不再新增扫描或新建组合记录。

存储投影基准 `scripts/benchmark_data_storage_projection.py` 的 `phase_3a`（默认 `all` 也包含）
仅调度仍受支持的历史组合平仓、checkpoint 轮换、读取及索引迁移测量。平仓沿用产物键
`single_combo_metadata_close`；新增组合归属的 `atomic_batch_combo_metadata_adjust` 与
`special_combo_identity_membership` 已退出 fixture 身份、timing / CPU / allocation 调度及验收要求，
`force_full_facades` 输出为空。旧 v1 产物中的退役测量行不参与当前验收；其余平仓一致性、资源和
checkpoint 门槛保留。历史组合 fixture 仅在临时 SQLite 中重放，不恢复任何退役业务写入。
回归见 `tests/test_research_performance_baseline.py::test_public_benchmark_completes_after_combo_retirement`。

### required-data 全局计划

每次 run 在抓取期权链前先完成一次全局决策：

1. 解析所有模板、标的覆盖项以及现行活跃策略（CSP、CC、Wheel 与已启用的持仓建议）要求。
2. 每个唯一标的只发现一次 spot 与到期日目录。
3. 按策略 DTE、strike 和 option side 生成精确到期日并集。
4. 用真实到期日数量估算 API 调用预算并拆 wave。
5. 所有标的计划完成后才检查缓存和执行抓取。

`fetch.limit_expirations` 不再裁剪正式策略 universe；底层抓取仍可保留该参数供非策略 CLI 使用。到期日发现失败时，全局计划 fail closed，不能用部分数据声称得到了“全局最优”。DTE 窗口仍有业务意义，窗口数量上限没有。

## 当前实现与兼容边界

当前开仓策略：

- `insurance_underwriting` 负责承保定价核心计算
- CSP post-filter 从 short-vol 风险评估切到承保定价评估
- CC post-filter 从 short-vol 风险评估切到承保定价评估
- CSP / CC 开仓配置使用 `insurance_underwriting`，不再接受 `short_vol`

实现映射：

- 承保定价核心：`domain/domain/insurance_underwriting.py`
- CSP 开仓入口：`src/application/sell_put_strategy_risk.py::enrich_and_filter_sell_put_underwriting`
- CC 开仓入口：`src/application/covered_call_strategy_risk.py::enrich_and_filter_covered_call_underwriting`
- 策略语义解析：`src/application/strategy_policy.py`
- 扫描上下文装配：`src/application/pipeline_context.py`

兼容边界：

- 开仓扫描证据使用 `scan_strategy_profile`，CSP / CC 的承保扫描记录为 `insurance_underwriting`。
- 历史 `enrich_and_filter_*_short_vol` 开仓别名及对应配置包装已移除，当前开仓只有 underwriting 入口。
- 历史 `short_vol` 解析只服务离线开仓研究；Close Advice 不消费该配置、字段或结论。
- 开仓 underwriting 不请求全局 Feishu Holdings 或全局期权上下文；CSP 候选的集中度使用账户级持仓与期权上下文。
- `yield_enhancement_mode` 与 `combo_yield` 均已退出活跃开仓策略、CLI 和账本写路径；旧 position/open/adjust event 仅在历史重放时读取，以保持历史风险画像。
- 历史封存的 Combo candidate snapshot 继续保留只读 load/validate/expand 兼容，避免改变旧快照 hash；新运行不再生成 Combo 开仓快照。
- YAML authoring、结构化配置编辑和 runtime JSON 校验均已收紧为硬报错 `CONFIG_ERROR`，**同时拒绝 `combo_yield`、`yield_enhancement` 与 `trade_intake.combo_reconciliation`**（详见 [CONFIGS.md](../CONFIGS.md)）。

不在本轮实现：

- 修改生产 `config.yaml` / `config.us.json` / `config.hk.json`

### 历史 Combo Yield 跨期收益与资金占用归因（历史只读/结案语义）

> 本节仅说明**历史已入账或历史快照回放中的 Combo Yield 语义**；新开仓与新组合配对均已退役。

Combo Yield 历史结算维护三种不同语义：真实现金流、canonical economic PnL 和 management
attribution。三者不能互相替代。

- Funding Put 收到的 premium 可以为 Participation Call 提供 funding，但不会把 Call premium
  再次记为 Put 周期损失。
- Participation Call 的 premium 是 Call 自身生命周期成本基础。Call 的 realized PnL 在 canonical
  close allocation 时确认；跨报表期间的价值变化来自 opening/ending marks。
- `strategy_group_id` 表示完整组合；Funding Put、Participation Call、assigned stock 和 residual Call
  分别使用 canonical lot identity 派生 lifecycle ID。
- 本版本支持一张 Funding Put、一张 Participation Call 和 Put 结束后的 residual-call tail；不实现自动
  roll 或一张长期 Call 对多个连续 Put cycles。

资金效率使用风险资本日，而不是净开仓现金流：

```text
Funding Put capital = strike * multiplier * remaining contracts
Participation Call capital = remaining opening premium debit
Assigned stock capital = remaining stock cost basis
capital_days = sum(capital * exact overlap days)
```

`Call debit - Put credit` 可作为资金来源说明，但不得替代 cash-secured Put 的 strike notional；否则
收到 premium 会人为压低风险资本分母。只有 PnL owner、capital owner 和时间窗口完全一致时才输出
annualized efficiency。

如果报表窗口跨过 Put close，而该时点没有精确 Call valuation mark，系统只报告完整 Call lifecycle 和
strategy-group PnL，不把 Call 价格变化启发式切分给 Funding cycle 或 residual tail。

### 执行价口径与时间基准约定

- **单腿开仓（CSP / CC）**：延续耐心限价挂单口径 `sell_limit = ceil_to_tick((bid + ask) / 2)`，并在候选指标中显式暴露 `half_spread_cost`（半价差冲击成本）；Daily Brief 仅在宽价差（`spread_ratio > 20%`）时附一行轻量提醒，窄价差不增加文案噪声。
- **平仓与移仓评估（以及历史双腿组合兼容口径）**：采用保守盘口可执行口径（卖腿用 `bid`、买腿用 `ask`），不以双腿 `mid` 虚高净贷记。
- **时间基准（`domain/domain/time_conventions.py`）**：
  - 资金占用与年化收益率统一使用自然日 `CALENDAR_DAYS_PER_YEAR = 365.0`；
  - 波动率估计与预期波动幅度（Expected Move）优先使用剩余交易日 `remaining_trading_sessions / 252.0`（`expected_move_time_basis = "trading_sessions_252"`），缺失交易日历时显式降级为 `dte / 365.0`（`calendar_fallback_365`）。
- **历史多腿情景与角色护栏（仅限历史 Combo 兼容/回放语义）**：
  - 历史 `csp_lc` 的 `scenario_score` 计入两腿对称到期盈亏（默认 `(-2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5)`，保留 `upside_only_scenario_score` 对照与 `downside_pnl_at_1_sigma` / `downside_pnl_at_2_sigma`）；配对 Call 角色为 `participation_call`（参与腿，非保护腿）。
  - 历史 `cc_lp` 的配对 Put 角色为 `protective_leg_role = "long_put"`（`single_leg_unwind_prohibited = True`），用于历史组合持仓解释与风险护栏。
