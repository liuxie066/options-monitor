# 开发经验

只记录真实发生、证据可追溯且能帮助下一次工作的教训。条目以当前代码和可核对回执为准。

## 使用与维护

- **开工与方案前查阅**：进入方案设计或实现前，按业务对象、模块与故障现象查阅相关条目，并对照最新需求、现行合同、当前源码与目标环境事实核清适用边界；经验只提供检查线索，不能覆盖最新合同、源码或环境事实。独立评审先基于目标、约束与原件形成判断，再对照相关经验，避免预设结论。
- **全阶段触发（含设计阶段）**：用户纠正业务假设、反例推翻设计、评审返工或实现缺陷/故障修复，均在当阶段判断是否沉淀可复用经验；纯方案设计在定稿、交接或暂停结束时即完成检查，不等到开发或返修阶段。
- **分类归档、去重与优先防复发**：条目按「业务认知 / 架构设计 / 工程实现 / 交付运维」归类。负责人核实每条经验的触发条件、错误原因、下次检查方式和可定位证据；原因尚未查明、未获确认的提案或线上未知事实不得写成结论。相同原因合并更新已有条目，规则变化时更新适用范围或标明失效，不保留相互冲突的建议。能用回归测试或自动检查防复发的问题，在实现授权范围内优先落实为回归测试/自动检查，再补充测试无法表达的原因与检查方式。
- **证据与内容边界**：证据使用提交 SHA、仓库相对路径、符号/测试名或可核对记录，不复制聊天记录、密钥及私人运行数据；不记录逐次任务流水账。
- **收尾核对与只读边界**：设计结束、返修完成及交付前，负责人核对实际新增/更新的条目编号与路径，或明确说明未写/暂缓原因（如无新增可复用教训、证据不足或无写入授权）。只读场景（纯审计、只读评审、无写授权的讨论或子任务）不直接修改 `LESSONS.md`，仅在回执中回传结构化候选与原件证据，交具备写入授权的负责人或下一次相关任务复核落库。

## 业务认知

### L002：持有不提醒，不能通过改名或临期例外绕过

- 触发条件：修改持仓通知筛选、优先级或展示文案，尤其是临期、低 Delta 和时间／事件提醒。
- 错误原因：既有合同要求继续观察不逐条展示，但筛选先把 `near_expiry_far_otm_hold` 纳入提醒，绕过了 hold 汇总；后续只修正提醒文案并补写文档，没有回查“不需要改变行动就不提醒”的原始原则。
- 下次检查方式：先检查最终行动；仅持有／继续观察的持仓只汇总，不因临期、低 Delta 或时间字段逐条提醒。独立有效的平仓／滚仓动作仍展示，无法评估仍计入缺口；原始 Brief 和持仓查询明细保留证据。用普通 hold、临期 hold、有效／无效时间字段及 hold 加有效滚仓覆盖文本和卡片，不以新文档或测试已通过代替业务原则核验。
- 证据：原原则见 `docs/OPTION_NOTIFICATION_EXPERIENCE_PRD.md` 的通知抑制规则（`5e114a273c`）；偏离见 `44933f738`，只修文案见 `ec8b43462`。回归见 `tests/test_daily_decision_brief_selection.py::test_hold_is_summary_only_even_with_near_expiry_or_event_time`、`test_near_expiry_hold_does_not_hide_valid_roll_advice` 及 `tests/test_daily_decision_brief_service.py::test_near_expiry_hold_preserves_source_evidence_without_notification_detail`。

### L003：同物理账户跨币种共享资金，严禁混淆原币、聚合资产、经济汇总、实际容量、预留未知与缓存时序

- 触发条件：设计或修改 CSP / Wheel Put 资金容量、现金担保占用、出金或指派扣款独立预留、跨市场资金投影、决策简报资金区块或资产指派情景。
- 错误原因：常见五类误判：① 把原币核算或“CNY 汇总不证明可调拨”误解为同物理账户不能跨币种共享资金，或反把 CNY 展示汇总当作可执行容量、跨账户/跨券商拼池；② 把 Futu 展示币种聚合资产（`fund_assets` + 有符号 `pending_asset`）当成原币明细，在单币种隔离时错误借用正聚合余额，或遗漏负余额/负聚合缺汇率时的 fail-closed 扣减；③ 将预留未知、锁表等 `sqlite3.OperationalError` 或只读未初始化静默降级为 `0.0`；④ 用市场代码替代券商/物理绑定，或让隐式用户 `runtime-root` 记录覆盖显式 `config` 导致读错库；⑤ 未强刷余额即解除出金预扣，或用旧现金快照搭配新持仓快照。
- 下次检查方式：设计评审与实现验收前逐项核对现行合同与源码：
  1. **原币与聚合资产归属**：现金（含负数）与期权担保按原币种（`CNY`/`HKD`/`USD`）独立核算；Futu 的 `fund_assets` 与有符号 `pending_asset`（正/零/负均有效，缺失或非法 fail closed）为展示币种聚合资产，只计一次、绝不冒充原币现金明细。
  2. **经济汇总**：完整 CNY 现金总额与“可用于期权开仓（折CNY）”仅作同批次有效汇率下的阅读汇总，不证明跨账户/跨券商/跨币种可调拨，也不替代实际容量；任一非零必要币种缺价、来源不可靠或存在占用缺口时完整 CNY 汇总必须不可用。
  3. **实际容量与三桶互斥**：仅在同一物理券商账户内按合约原币种计算，先扣独立提现预扣，再扣三类按张互斥的 Short Put 预留（`open` / `pending_attribution` / `assigned_pending_confirmation`）及 active Wheel Put intent、同轮先占 claim，不叠扣；无异常隔离时，具备 `capacity` 资格的冻结汇率将他币种有效正余额及正聚合余额并入本币可用池以支持多张整手（默认不加 `0.95` 等折扣，可选 haircut 只折非本币正余额、不缩减负缺口），已知负缺口全额折算扣减；仅当某外币/聚合**正**余额缺汇率被跳过时，才按“剩余已知资金池能否覆盖一张合约”决定是否阻断。各候选共享现金池且手数不可相加；长桥仅用分币种 `available_cash`（不叠加 `total_cash`、融资或购买力），历史股票卖出净收入只作 Wheel Put 价格预算、绝不加入物理现金。
  4. **预留未知与异常隔离**：已知无占用为 `0.0`，严格区别于未知 `None`——`assigned_usable=False` 时必须输出 `assigned_reserved=None`、`total_secured=None`、`conservative_available=None` 且 `scope_status="unavailable"`；状态库 `read_state` 在连接为 `None`、查询无行或捕获 `sqlite3.OperationalError` 且仅为缺表（`no such table`）时按无记录返回 `None`，其余 `sqlite3.OperationalError`（如锁表）必须传播 fail-closed，严格区分无记录（`None`，不得当作零）、读取失败与已知零（`0.0`）；无持久基线的只读路径（`?mode=ro`）不写盘、不按年龄豁免，保守计入 `pending`。部分币种缺失（`scope_status == "partial"` 且 `blocked_currencies` 明确）时，阻断受污染币种与完整 CNY 汇总，未污染币种按严格单币种隔离继续可用——禁止借用任何非本币正余额及任何正聚合余额（即便 `disp_ccy == native`），受污染币种已知赤字立即 fail-closed，未污染第三币种或负聚合已知赤字经汇率扣减（缺汇率则 fail-closed）；缺口币种不明或快照不可信则整账户级 fail-closed。无论是否隔离，非本币/聚合**正**余额缺汇率可跳过（仅无可用已知资金或不足覆盖一张合约时阻断，如 `USD 10,000`、`HKD +7,800` 缺汇率：单张 ≤ `USD 10,000` 可用、超过则阻断），**已知负缺口**缺汇率必须立即 fail-closed（即使本币足够，如 `USD 10,000`、`HKD -7,800` 缺汇率直接阻断）。
  5. **来源归属与缓存时序**：券商归属按账户配置与物理绑定隔离，绝不用市场代码（`US`/`HK`）替代券商过滤；解析账本与独立预留库时，显式 `config` 优先于隐式用户 `runtime-root` 记录，同时保留 `OM_RUNTIME_ROOT`、`runtime_root_scope` 与调用方实时 `runtime_root` 优先级。出金自动匹配解除与人工 `settle` 释放预扣前均须 `refresh_cache=True` 强刷余额并校验有符号 `pending_asset` 且事务落库成功（强刷仅降低本地旧缓存滞后，不构成银行入账证明）；禁止旧现金快照搭配新持仓快照，查询/扫描/Wheel 写意图前以本地 `mode=ro` 复核预留库与实时账本一致性。
- 证据：合同见 `docs/candidate_strategy.md`（§5.3）、`docs/OPTION_NOTIFICATION_EXPERIENCE_PRD.md`（§11.1–§11.3）、`docs/EXCHANGE_RATE_FACT_DESIGN.md`、`docs/PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md`、`docs/WHEEL_STRATEGY_PRD.md`（§13.6）、`CONFIGS.md`，以及 `main@37352e633`（PR #1627 合并提交 `6366dee2e` / `de9a3a483`）的 `docs/ASSIGNMENT_CASH_RESERVES.md` 与 `docs/WITHDRAWAL_RESERVES.md`；源码 owner 见 `domain/domain/cash_occupancy.py::classify_cash_secured_availability`、`domain/domain/cash_occupancy.py::project_cash_occupancy`、`domain/domain/risk_capacity.py::split_layered_cash_for_capacity`（`de9a3a483`）、`domain/domain/risk_capacity.py::compute_sell_put_effective_cash`、`domain/domain/risk_capacity.py::allocate_wheel_put_cash_capacity`、`src/application/cash_totals.py::sum_by_currency_to_cny`、`src/application/ledger/wheel_capacity.py::build_shared_cash_capacity_fact` 与 `src/application/assignment_cash_reserve.py::read_state` / `observe_assignment_cash_reserves`（`de9a3a483`）；关键提交见 `163697604`、`de9a3a483`、`6366dee2e`；回归测试见 `tests/test_cross_market_cash_occupancy.py::test_single_currency_isolation_positive_and_negative_across_endpoints`、`test_wheel_put_finalize_partial_marks_blocked_branch_unavailable_and_revalidates`、`test_major4_wheel_put_partial_third_currency_deficit_stale_or_missing_fx_marks_unavailable`，`tests/test_risk_capacity.py::test_sell_put_effective_cash_uses_positive_foreign_cash_without_haircut`、`test_sell_put_effective_cash_marks_stale_fx_while_keeping_native_cash`、`test_sell_put_effective_cash_blocks_when_missing_fx_is_needed`、`test_sell_put_effective_cash_fails_when_foreign_lock_fx_is_missing`、`test_sell_put_effective_cash_blocked_isolation_does_not_increment_usable_components`，以及 `main@37352e633` 的 `tests/test_futu_cash_capacity_and_assignment_reserve.py::test_ce02_signed_pending_asset_and_aggregate_isolation`、`test_ce07_withdrawal_force_refresh_auto_and_manual_settle`、`test_r7_01_read_state_sqlite_operational_error_fails_closed`、`test_r7_04_cash_occupancy_unknown_assigned_reserve_emits_none_not_zero`、`test_r9_01_explicit_config_beats_user_runtime_root_record`。

## 架构设计

### L004：Wheel 分支由合规前序指派创建，分支、推荐、显式意图与成交边界不得混淆

- 触发条件：设计或修改 Wheel 生命周期、候选推荐、显式 intent、交易归属、共享现金/持股占用，或涉及可选能力与资金/股份预留边界的方案。
- 错误原因：设计容易混淆四类不同对象或从可选能力倒推实际用法：例如误把候选推荐、分支启动或未归属仓位当作持久预留，误以为所有 Wheel 成交必须先创建显式 intent 才能关联，或看到代码提供可选能力（如 Wheel 显式 intent、挂单/券商 `frozen_cash` 概念、可选插件或激活机制）就假定线上必然启用/使用，进而据此新增持久冻结状态或默认阻断流程。
- 下次检查方式：设计评审与实现验收前逐项对照现行合同与源码核验：
  1. **分支创建条件**：只有符合条件的权威指派才创建 Wheel 分支——普通 CSP、普通 CC 或身份与成员均已验证的外部 Combo Yield 卖腿（`csp_lc` `funding_put`、具备独立足额非重叠正股证明的 `cc_lp` `short_call`）的权威指派，按事件发生时间唯一命中持久化 `(market, account)` 历史 `wheel_activation_windows` 且来源开仓、交割单位和币种有效、无冲突或活跃 Wheel 股票重叠时，创建 `active` bootstrap 分支（其中外部入口仅缺乘数 provenance 或交割现金事实时保留可见阻塞分支并带人工复核原因，冲突或无效事实则拒绝创建）；既有 Wheel 内部 `active` 分支的指派无论当前窗口是否开启，在来源与证据完整时均为实际转换量创建 `pending_decision` child，须显式 `start` 才进入监控。启用前或关闭窗口 gap 内的历史指派永不回溯补建，重放不补建历史分支，证据缺口或冲突时 fail closed。
  2. **四类对象严格分层**：
     - **分支（Wheel branch）**：权威指派建立的持久生命周期身份（`wheel_branch_id`）；`start` 只启动监控，不创建 intent、不预留额度、不下单。
     - **推荐（candidate / recommendation）**：单次冻结快照内的开仓/轮转建议与展示分配；展示不代表用户已采用，不形成持久 broker 或 ledger 预留/冻结，也不替代成交关联证据。
     - **显式意图（explicit intent）**：用户显式采用特定封存候选并给出 `expires_at_ms` 后在本地账本写入的可选预留，仅在有效期内占本地预留额度并参与归属竞争，取消或过期即释放，不产生 broker 订单副作用。
     - **成交（confirmed trade / fill）**：进入 `trade_events -> position_lots` 的权威经济事实；broker 成交不携带内部策略归属，在 v2 归属规则下满足唯一合法 active 分支及完整竞争/容量证据的成交可在无 intent 时自动关联，不满足则进入 `linkage_unresolved` 待人工确认；无论是否已归属，真实未平仓仓位均立即计入物理持股或现金占用。
  3. **不从可选能力推断实际使用或新增冻结**：存在可选能力（如显式 intent、可选券商/PM 插件或配置开关）不证明用户必然使用或目标环境已启用，目标环境状态须以有效配置、持久回执或运行证据核实；普通 CSP/CC 明确不额外读取或扣除待成交挂单与 `frozen_cash`，Wheel 除显式有效 intent 与真实未平仓仓位外不新增隐式持久冻结。
- 证据：合同见 `docs/WHEEL_STRATEGY_PRD.md`（§4.3–§4.4、§6、§7.1、§8、§13.3–§13.6、§13.8）、`docs/candidate_strategy.md`（§5.3、§6.3）、`docs/DECISION_HISTORY_PRD.md`（§7–§8）与 `CONFIGS.md`（可选能力与长桥账户）；源码 owner 见 `src/application/ledger/wheel_trade_companions.py::plan_wheel_assignment_companion`、`src/application/ledger/wheel_trade_companions.py::append_wheel_trade_companions`、`domain/domain/wheel/projection.py::project_wheel_branches`、`domain/domain/wheel/intents.py::plan_wheel_put_intent_create`、`domain/domain/wheel/intents.py::_plan_intent_consume` 与 `domain/domain/strategy_membership.py::resolve_trade_attribution`；回归测试见 `tests/test_wheel_assignment_companions.py::test_ordinary_covered_call_assignment_bootstraps_active_put_branch`、`tests/test_wheel_assignment_companions.py::test_external_cc_lp_short_call_assignment_starts_put_branch`、`tests/test_wheel_workflows.py::test_assignment_starts_wheel_and_manual_end_is_cas_idempotent`、`tests/test_wheel_workflows.py::test_assignment_replay_does_not_backfill_wheel_start`、`tests/test_wheel_workflows.py::test_wheel_call_intent_create_and_cancel`、`tests/test_trade_attribution.py::test_attribution_arbitrates_all_strategies_without_priority` 与 `tests/test_trade_attribution.py::test_rule_wheel_exempts_exhausted_competitors_but_preserves_fail_closed_boundaries`。

## 工程实现

### L001：采集验收必须覆盖真实适配器和完整窗口

- 触发条件：新增定时研究采集、供应商方法或合约分片，尤其是60秒固定窗口。
- 错误原因：公司行动测试的fake gateway自行提供了`get_rehab`，真实`FutuGateway`却缺方法；分片测试时钟不推进，未暴露CLI启动、目录计量、归档初始化及逐片连接累计耗尽窗口。两个缺陷分别表现为方法调用`AttributeError`与末片`deadline_expired`。
- 下次检查方式：用真实gateway/client、仅替换SDK传输验证方法和错误映射；用完整分母通过真实planner/collector/limiter，显式计入连接和供应商时延；验证准备阶段无请求/无claim，重放不重复采集，线上再按回执核对应采与实采。对旧实现做定向对照时核对实际失败断言：连接数不符合预期只能证明连接复用有判别力，不能据此宣称复现了deadline故障。
- 证据：`tests/test_futu_gateway_rehab.py`、`tests/test_research_collection_window.py`，尤其是`test_full_market_roster_finishes_in_sixty_second_slot`的采集结果与连接数分别断言；适配与共享连接修复见PR #992。当前限制与修复边界见`docs/RESEARCH_WATCHLIST_SCOPE.md`的采集窗口与公司行动适配。

### L007：聚合回执不得只按通知事件名合并，须核对同事件承载的不同业务事实并扁平化展示行

- 触发条件：修改生命周期或批量对客回执摘要（如 `build_trade_lifecycle_notification_batch_message`），合并同类状态或省略冗余字段时。
- 错误原因：不同生产路径均可生成 `transition_type="option_leg_closed"`——等待结算证据通常由 `domain/domain/option_close_reason.py` 直接给 `public_transition` 并经 `writer_lifecycle_state.py` 透传，而部分处理状态（`partially_resolved`，尚有未确认余量）既可在状态路径携带 `close_reason`，也可在分配路径由 `writer_lifecycle_support.py::_lifecycle_notification_transition` 与 `writer_lifecycle_allocation.py` 另带 `allocations`/`terminal_event_ids`；展示层若仅按 `transition_type` 合并并丢弃这些字段，会把部分指派/部分平仓案件与普通待结算案件错误合并成同一句摘要，掩盖逐项差异。同时未对展示行整体扁平化时，异常多行字段可能破坏 flat markdown 结构。
- 下次检查方式：设计或修改聚合通知前，逐一核对全部 producer 的实际载荷与状态映射（`writer_lifecycle_support.py`、`writer_lifecycle_allocation.py`、`writer_lifecycle_evidence.py`、`writer_lifecycle_state.py`、`domain/domain/option_close_reason.py`），确认同一 `transition_type` 是否承载不同业务事实，同一分配载荷跨确认、更正与部分处理三分支是否保留已知数量，并分别验证缺失原因与未识别内部码/原因；用“同事件名不同事实（如部分处理中 vs 等待结算证据）”、“确认/更正指派数量与未知原因”及“异常多行字段”反例补齐回归测试。
- 证据：`src/application/trades/receipt.py::_batch_member_effective_state` / `_batch_partial_resolution_detail` / `build_trade_lifecycle_notification_batch_message`、`src/application/ledger/writer_lifecycle_support.py::_lifecycle_notification_transition`、`src/application/ledger/writer_lifecycle_allocation.py`；回归见 `tests/test_trades_receipt.py::test_lifecycle_batch_distinguishes_partially_resolved_from_plain_option_leg_closed` 与 `test_lifecycle_batch_flattens_multiline_fields_to_preserve_flat_markdown`。

### L010：OpenD 跨年查询成功仍可能只返回当年交易日

- 触发条件：休市估值或候选参考需要跨年确定下一次开盘。
- 错误原因：跨年请求返回当年行且状态成功，无法据此判断次年是否已有日历。次年单查成功但为空，也不能推断整个区间休市；仅校验首开盘或信任自报会话摘要会漏检首日之后的中间漏日/周末/半日市错配，先 `to_dict` 会把空 DataFrame 误判为原生空列表；若领域单段分支未按实际年份拒绝跨年区间或分段首段未约束同年，调用方合并两段为单段即可绕过次年完整校验与跨年午休门禁。
- 下次检查方式：分别核对两段原生回执及市场本地日期，次年空必须核对原始 Python `list`（禁止先 `to_dict`）；领域层普通单段按实际年份严格拒绝跨年并约束分段首段保持单年内（独立保留 v1 历史路径）。已审核年份的原生次年非空须与整个请求区间的完整交易日集和时段类型完全匹配（含首日之后中间漏日、尾日、周末与半日市），并在 domain 按固定 SHA-256 复验官方原始载荷后独立推导完整区间，不复制日历表也不信任重算自报摘要。仅在当年有效且次年完整成功返回原始空列表时，才考虑有独立来源凭证的已审核计划。重验时区分已完成收盘与计划开盘，计划不能证明实际收盘，跨年午休等盘中休市时段两端均 fail closed。
- 证据：#1662、`src/application/opend_market_snapshot_fetching.py::fetch_market_calendar_receipts`、`domain/domain/scheduled_calendar_policy.py`、`tests/test_cross_year_closed_market_calendar.py`。

### L009：同一失败测试 ID 不等于同一根因，对照验证须核对真实失败步骤与断言并隔离环境干扰

- 触发条件：基线与改动版在相同环境中出现完全相同的失败测试 ID 集合，尤其是外层仅报 `blocked` 或聚合状态的多阶段验证。
- 错误原因：测试 ID 集合相等只能证明哪些用例失败，不能证明失败步骤与根因相同；当外置临时根或上级 `pyproject.toml` 触发环境型失败（如嵌套 pytest JUnit 名称漂移）时，可能掩盖改动本身引入的真实回归（例如普通无源码目录测试仓被意外注入 `PYTHONPATH` 导致内嵌断言失败）。
- 下次检查方式：先比较基线与改动版的真实失败步骤、子进程错误输出和具体断言；在不放宽任何断言的前提下隔离已知环境干扰，再对同一份输入重跑复核。只有具体失败步骤、断言与隔离复核结果均一致，才可归因为既有环境或基线问题。
- 证据：`scripts/code_health_repair.py::worktree_pythonpath`、`scripts/code_health_repair.py::PRODUCTION_ROOTS`、`tests/test_code_health_pull_requests.py::test_sanitized_host_test_environment_ignores_ambient_pythonpath_and_secrets`、`tests/test_code_health_repair.py::test_verify_tests_prefers_worktree_plugin_source_over_installed_package` 与 `tests/test_code_health_repair.py::test_untouched_review_task_migrates_stale_dependency_base_to_verified_target`。

## 交付运维

### L005：官方插件目录变更时须无截断核查跨文件发布资产总数，文档优先按资产组成描述而非多处硬编码数字

- 触发条件：新增、内置化、改名或退役官方能力（变更 `src/application/plugin_runtime.py::PLUGIN_CATALOG` / `PLUGINS`），涉及 Release 通用核心资产集合、安装与发布文档或发布演练测试。
- 错误原因：退役 `group-query-bot` 并收编官方能力内置化导致外置 wheel 与通用核心资产总数变化时，两类遗漏容易引发返工：① 定向回归未覆盖 `tests/test_runtime_release.py` 中的核心资产数断言，首轮全量测试才暴露数量失配；② 跨文件检索输出在中部被截断，遗漏隐藏 CI、未忽略新增文件、根目录文档（如 `docs/INSTALL.md`）及测试中的旧包分发名、旧命令与多处重复硬编码的中英文旧数字。
- 下次检查方式：schema 3 之后，以 `src/application/plugin_runtime.py::PLUGIN_CATALOG`（`PLUGINS`）为唯一能力目录真源，以 `.github/ci/release_checks.py::core_publication_assets` 为唯一核心资产真源（历史 `plugin_release`、独立插件清单与外置 wheel 构建测试仅作历史边界背景，不再作为现行真源）；全仓无截断检索须覆盖隐藏 `.github/`、未忽略新增文件、根目录文档与 `tests/` 的旧包分发名、旧命令、中英文数字及中文操作语义（如“重新安装对应本地插件”“源码插件”“已安装的飞书插件”“已安装 PM 插件”“单独安装零到多个券商插件”），并区分真实版本原码实测与旧接口形态模拟；安装、配置与运维文档及测试优先按资产组成与真源动态派生，避免多处硬编码数字或遗留已退役步骤；定向验证必须纳入 `tests/test_runtime_release.py`、`tests/test_release_workflow.py` 与 `tests/test_source_distribution.py`。
- 证据：`src/application/plugin_runtime.py::PLUGIN_CATALOG`、`.github/ci/release_checks.py::core_publication_assets`、`docs/INSTALL.md`、`docs/RELEASE_PROCESS.md`、`CONFIGS.md`、`docs/WITHDRAWAL_RESERVES.md`、`docs/DEPLOY_LINUX_MAC.md`、`tests/test_runtime_release.py::test_local_rehearsal_universal_core_assets_readback_and_ready`、`tests/test_release_workflow.py::test_core_publication_verifies_all_core_assets_and_finalizes_ready_or_failed` 与 `tests/test_source_distribution.py`。

### L006：外置插件收编内置时，须在切换前技术阻断旧控制器，并按归属、双份元数据回填、新鲜度与同树准入全链核验

- 触发条件：将原外置插件收编内置、变更默认功能开关，或涉及旧版升级控制器（含自动升级 timer）与新版 `om update apply` 跨版本迁移、无 profile 配置归属、YAML authoring 合并与全局配置开关。
- 错误原因：① 仅靠文档提醒或受管插件清单校验无法阻断“无受管且未装旧插件、旧配置 `enabled=true`”的旧控制器直升路径，且所有能切换 `current` 的入口（含同 `--prefix` 非受管 `scripts/install.sh` 与跨界 `om update rollback --to-version <内置版>`）都可能绕过首次迁移或跳过当前目录遗留退役插件检查，并行换 `--prefix` 安装若未配 `--no-install-cli` 与独立运行根也会静默接管共享 `$HOME/.local/bin/om` 并复用旧配置；且 `--no-install-cli` 提示若出现裸 `om`、未先 `cd` 的直接绝对路径调用（在含旧 `src/` 工作目录下会优先加载旧源码）或未对动态含空格路径做 `shlex.quote`/单引号转义，用户照单执行仍会误命中旧 wrapper、旧模块或拆断路径参数；② 迁移把 YAML 写到 `upgrade_staging` 编译后若仅回填 `_generated` 而漏改 `_resolved.config_yaml_path`（市场及 Bot JSON），下游（如 `bot/control/symbol_operations.py`）会定位到暂存文件并在清理后失效；③ 无 profile 部署若只在开关变化时才重编、或单市场 profile 与多市场共享作者 YAML 未分开校验市场归属，会遗漏未纳入部署的市场快照或误改共享根开关；④ 仅读旧 JSON 未结合快照市场身份校验与作者 YAML 显式关闭意图，会把作者已显关的市场逆写开启或漏检错市场快照，且仅凭文件名或路径不能授权覆盖无归属证据或 `_resolved`/`_generated` 含非 Bot、非 YAML、市场身份反证的兼容副本（如 `config.assistant.json`）；⑤ 未用 `0600` 原子写盘（且保留 `.upgrade-tmp` 约定）或将最终 `committed` manifest 写盘留在回滚 `try` 块外，会泄放权限或在末步故障时残留已切换状态；⑥ 内置准入先 `.resolve()` 再判 `is_symlink()` 会使目录软链检查失效，且测试 fixture 仅按顶层包名或未清理点号内置模块及其子模块的 `sys.modules` 缓存，会在同 worker 前序测试已加载真实包时触发跨树准入拒绝；⑦ 对旧控制器的静态解析、枚举回退与回执读取未分别取证，或桩掉旧版 `_ensure_release_runtime`/`validate_runtime`、写死单平台 bundle manifest 时，易误判真实首个失败点或导致跨平台失效；⑧ 清理或 venv 准备前未校验未解析 `target_dir` 身份与完整 7 项 schema-3 目录会提前触碰异常目标，而回滚路径若把未知目录、空 v2/缺 market 提供方、或缺失 `plugin_runtime.py` 但保留共用 `domain/domain/close_advice.py` 的现代版放行作健康历史版本，会破坏回滚前置拒切契约；可选 SDK 选择若另行折叠 YAML 市场键大小写或空白（而非复用运行时精确小写键）、或在无 profile 场景下借多回调归属表让 YAML 遮蔽独立/过渡态 JSON、或安装入口未以 `prefix/current` 解析 `previous_dir` 并在无 `previous_dir` 时放任相对路径双目录歧义，会造成安装与升级口径分裂、漏装活动长桥 SDK 或伪键误装；回滚照搬新建精简 venv 规则会误拒合法预装 SDK；可选 SDK 懒加载入口未校验固定版本会与诊断口径脱节，而文档若宣称“读取缓存前失败”却未核对实际缓存命中返回点，会产生文档与实现失配。
- 下次检查方式：设计评审与实现验收前逐项核验：
  1. **全部 `current` 切换入口前挡实测与目标前置闸门**：升级清理或准备 venv 之前，先校验未解析 `target_dir` 身份（非软链、位于 `releases_root` 内、非 `previous_dir`、`VERSION` 匹配）及目标代际与完整 7 项 schema-3 内置目录；回滚预览与确认切链前均须严格验证历史目录确有有效能力证据（拒绝未知/缺目录、空或无 market 提供方的 v2/v1 目录，以及缺 `plugin_runtime.py` 但含 `src/application/plugins`、`domain/domain/position_advice`、`close_advice_contracts.py`、`plugins/` 或现代 `close_advice.py` 引用的损坏现代版；保留健康真实 v2/v1 与无现代标记的早期 `legacy_builtin`）；对历史未改版（如 `v4.6.124`）须仅隔离外部网络/I/O、保留旧版 `_ensure_release_runtime` / `validate_runtime` / `resolve_release` 完整运行时链并在平台自适应（`linux-x86_64` / `macos-arm64` / `macos-x86_64`）bundle manifest 下实测，核对真实首个失败点与 `.om-plugins` 逐文件前后 SHA-256 摘要，并区分原码实测与旧接口形态模拟；同时核验同 `--prefix` 非受管 `scripts/install.sh` 跨界重装（保留全新安装与同代重装；普通 wrapper 的默认 release 根与并行 `--no-install-cli` 显式运行根以相反配置做对照，不共享旧 wrapper/配置；安装提示与阻断文案严禁裸 `om` 或未先 `cd` 的直接绝对路径，动态/含空格路径必须经 `shlex.quote` 或单引号转义，并在旧 `src/` 工作目录、旧 wrapper 置首 `PATH` 下用真实 `uv` 隔离安装并实际执行打印命令，实测验证新版 release 模块来源、独立 `OM_RUNTIME_ROOT` 及旧 wrapper/配置不变）、跨界 `update rollback` 与旧仓 `.om-plugins/<hash>/` 内真实 `.lock` 须结合可归属回执识别回收。
  2. **配置归属、多市场独立 SDK 作用域、双份元数据回填与文档口径核实**：从默认生产者和真实消费者反推全部输出位置（市场快照、默认 `resolved/config.bot.json` 及确有 `_generated`/`_resolved` 归属证据且无非 Bot/非 YAML/市场身份反证的兼容副本；无归属证据或含反证的 `config.assistant.json` 不得覆盖，也不得要求真实旧副本新增字段）；单市场 profile 与多市场共享 YAML 分开核归属，存在未纳入管理目标的声明市场时预览与确认均 fail closed 拒写；可选 SDK 选择须区分两类作用域：有 profile 市场范围（`markets`、`config_paths`、`config_sources`、`config_authoring` 任一显式声明）时维持严格选源，且 `_yaml_uses_longbridge` 须先按 `allowed_markets` 过滤再校验具体市场值类型（避免未选市场的无效值阻断单市场部署，含该市场或无范围仍严格拒绝）；无 profile 市场范围时安装与升级共用 `resolve_optional_sdk_selection`，YAML 市场发现与 `_yaml_uses_longbridge` 共用 `src.application.config_primitives.configured_markets`（精确小写 `us`/`hk`，不折叠大写或空白），配置重建与 SDK 选择共享 `bot_snapshot_counter_evidence` 判据并保持认可的 Bot 来源一致（保留显式 `bot_config_path`/`resolved/config.bot.json`/`config.bot.json` 语义，额外探测未命中的 `config.assistant.json` 且仅纳入合法 JSON 对象、无反证并声明 YAML 的旧副本，跳过反证与手写无来源副本），逐份校验全部存在的 `config.us.json`/`config.hk.json`、Bot 快照、`runtime_root/config.yaml` 与快照声明 authoring YAML，**任何 YAML 不遮蔽 JSON**，长桥与飞书分别对全部有效来源取保守并集、任一来源损坏/错市场/缺失即拒绝；安装路径在 `prefix/current` 为目录时以其解析路径作为 `previous_dir`，无 `previous_dir` 时快照相对 `config_yaml_path` 在 `effective_release_root` 与 `runtime_root` 下若同时命中两个不同文件必须拒绝、唯一或同文件去重才可读、均无拒绝；升级新建精简 venv 拒绝未启用可选 SDK，回滚既有 v3 允许合法预装（如 `--with-feishu`/`--with-broker-longbridge`）但仍强制启用 SDK、完整 7 项内置与零退役 `om-*-plugin` 分发；可选 SDK 业务懒加载入口（如 `LongbridgeGateway`）须在真实构造前校验固定版本并保留测试注入，且文档若描述“读取缓存前”等约束，须对照实际缓存命中返回点核验真实时机；同一快照内 `_resolved.config_yaml_path`、`_generated.config_yaml_path` 与 `_generated.sources[*].path` 须相互校对一致（冲突则预览/确认均拒写）；覆盖有 profile、无 profile 相邻 `runtime/config.yaml`、无 profile 自定义 YAML 与纯裸 JSON 四类部署；复用 `config_authoring_transaction.py` 正式回填同时更新市场及 Bot JSON 的 `_generated` 与 `_resolved`，移除临时 `upgrade_staging` 后实测新鲜度、身份、setup 同口径及下游路径发现均指向正式 YAML；验证开关未变与重复升级均触发重编；校验旧 JSON=`true` + 作者显关 `false` 保留关闭、默认省略延续开启、损坏/错市场/冲突归属 fail closed。
  3. **CLI 共享别名防穿透、权限回滚、同树准入与零环冷启动**：YAML 含 `&anchor`/`*alias` 共享块时禁止原地写入（须重建字典打破共享引用），并在 CLI 预览与回读前对比修改前后显式市场覆盖值；在 `umask 022` 下核验 staging/backup/commit/restore 全程 `0600` 并注入最终 `committed` manifest 失败证明全量回滚；内置模块准入须逐级先判 `is_symlink()` 再 `.resolve()` 防树外软链逃逸（同时允许 release 根软链）；通过纯契约叶模块维持 0 生产循环依赖与冷启动不加载，测试 fixture 在改指 `code_root` 时按完整点号路径隔离并还原目标内置包及其子模块的 `sys.modules`。
- 证据：规则与实现见 `docs/RELEASE_PROCESS.md`、`CONFIGS.md`、`scripts/install.sh`（`guard_cross_boundary_upgrade`、`guard_supported_target_release`、`validate_installed_release`、`print_next_steps`）、`.github/ci/verify_uv_install.py`、`src/application/plugin_runtime.py::PLUGIN_CATALOG` / `OFFICIAL_BUILTIN_PLUGIN_IDS` / `classify_release_generation` / `parse_release_plugin_catalog` / `builtin_plugin_available`、`src/application/optional_sdk_selection.py`（`bot_snapshot_counter_evidence`、`resolve_optional_sdk_selection`、`resolve_install_effective_sdk_selection`）、`src/application/config_primitives.py::configured_markets`、`src/application/plugins/broker_longbridge/__init__.py::LongbridgeGateway`、`src/application/service_cleanup.py`、`src/application/service_upgrade.py::_validate_upgrade_target_dir` / `_validate_v3_upgrade_target_generation` / `_validate_historical_rollback_target` / `_resolve_upgrade_optional_sdks` / `_validate_builtin_and_sdk_runtime` / `_discover_no_profile_authoring_targets` / `_plan_position_advice_migration` / `_retarget_staged_rebuild_command` / `_write_private_bytes` / `_commit_prepared_runtime_configs`、`src/application/config_authoring_transaction.py::_retarget_runtime_metadata` / `_retarget_bot_metadata`、`src/application/config_features.py::feature_document` / `close_advice_market_override_info`、`src/interfaces/cli/feature_ops.py`、`domain/domain/close_advice_contracts.py`；回归见 `tests/test_v46124_cross_boundary_refusal.py`（`test_host_bundle_platform_matches_v46124_runtime_bundle_for_linux_and_macos`、`test_entry2b_*` 等）、`tests/test_builtin_consolidation_upgrade_cleanup_and_sdk.py`（`test_r1_01_*`–`test_r1_07_*`、`test_r2_02_*`、`test_r2_03_*`、`test_r4_02_*`、`test_r4_03_*`、`test_s8_03_*`、`test_s9_03a_*`、`test_s9_03b_*`）、`tests/test_plugin_admission.py::test_list_and_runtime_share_builtin_version_expectation`、`tests/test_position_advice_package_upgrade.py`、`tests/test_position_advice_optional_package.py`、`tests/test_position_advice_install.py::test_r5_execute_actual_printed_no_install_cli_guidance_from_old_src_cwd`、`tests/test_verify_uv_install.py` 与 `tests/test_cli_feature_configuration.py`。

### L008：跨升级保留状态验收须核对升级前成员集合与真实加载属性，不得仅凭当前采样或合成属性放行

- 触发条件：修改升级验收脚本、跨版本服务/timer 启停状态保活策略，或编写离线 systemd 状态模拟测试与相关操作文档。
- 错误原因：在 `scripts/release_acceptance.py` 为 `om service drift` 引入 `--preserve-activation-state` 透传时，仅保存了 `preserved_activation_count` 且 `summarize` 仅遍历基线旧 timer 集合，而只读 `service drift` 会在验收当下重采样所有已安装受管 timer，导致目标 release 新增但处于 `disabled`/`inactive` 的受管 timer 被误判为既有暂停而通过验收；此外，测试 fixture 对 `UnitFileState=masked` 单元硬编码 `LoadState=loaded`，掩盖了脚本既有 `LoadState=loaded` 闸门，使 CLI 帮助和文档超范围宣称支持所有 `masked` 单元。
- 下次检查方式：跨升级状态保活必须校验 `service.drift` 返回的完整 `preserved_activation_units` 列表与计数，并逐项核对每个保活单元都存在于升级前基线且原为暂停/禁用状态；新增却未激活的受管 timer 或缺失/不一致的保活成员证据必须阻断（不误伤未受管自定义单元或既有 `#510` 信息性 warning）；离线测试构造 systemd 属性须还原真实联动值（如 `masked` 对应 `LoadState=masked`），并补齐既有闸门保护用例，文档与帮助文本严格对齐实际闸门边界。
- 证据：实现与文档见 `scripts/release_acceptance.py::_validated_preserved_units` / `_cli_check` / `summarize` / `main` 与 `docs/RELEASE_PROCESS.md`；回归见 `tests/test_release_acceptance.py::test_added_managed_timer_paused_is_rejected_under_preserve_activation_state`、`test_added_managed_timer_active_and_unmanaged_custom_timer_pass_under_preserve`、`test_preserve_missing_or_invalid_preserved_units_evidence_never_passes`、`test_baseline_active_timer_reported_as_preserved_fails_membership_check`、`test_masked_timer_with_load_state_masked_remains_blocked_by_load_state_gate` 与 `test_preserve_cli_help_notes_load_state_gate_without_overclaiming_masked`。

## 条目模板

```markdown
### L<编号>：<可复用的教训>

- 触发条件：<任务类型、入口、环境及适用范围>
- 错误原因：<实际失败、设计误判或已查明的根因>
- 下次检查方式：<设计/实现何时检查、核对哪些合同/源码或命令测试、如何判断通过>
- 证据：<提交 SHA、仓库相对路径、符号或回归测试名>
```
