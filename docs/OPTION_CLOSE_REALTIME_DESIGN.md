# 期权实时开平仓与迟到原因设计

状态：设计已确认；Impl A/B 已实现并通过隔离验证，部署状态以运行环境为准。既有合同见
[Futu 成交与期权生命周期](FUTU_TRADE_HOLDINGS_SYNC.md) 和
[期权收益](OPTION_PERFORMANCE_DESIGN.md)。

## 目标与边界

经券商成交证实的期权开仓、平仓，按成交数量和成交时间立即更新 canonical
`trade_events -> position_lots`。平仓原因（正常买卖平仓、到期失效、指派、行权）
可在结算证据到达后补齐。平仓原因未定不使已确认平仓重新显示为 open；收益率
是否可算由实际现金、费用和资本占用证据决定，胜率仍等待原因。

本设计只覆盖今后通过受控 intake 接受的成交。历史已接受但未写终结事件的
case（包括 2026-09-30 约 20:48 CST 只读观察到的 `lx/0700.HK/430P` 四张）
须另作只读盘点、预览和授权修复；
不自动迁移，不写生产账本，不发通知或交易。

## 当前责任归属

| 责任 | owner |
| --- | --- |
| 零价 close 入口与预览 | `src/application/trades/lifecycle.py::_resolve_zero_price_option_close` |
| 平仓原因领域决策 | `domain/domain/option_close_reason.py::resolve_close_reason` |
| 公开记账边界 | `src/application/ledger/api.py::record_zero_price_option_close` |
| 单事务即时经济平仓 | `src/application/ledger/writer_lifecycle_evidence.py::record_zero_price_option_close_atomically` |
| 待定原因与精确 replacement | `src/application/trades/lifecycle_reconciliation.py`、`src/application/ledger/writer_lifecycle_allocation.py` |
| 经济事实、资本时间与原因待定收益 | `domain/domain/ledger/economics.py`、`domain/domain/performance/weighted_reducer.py` |

新成交入口原子写入已确认经济平仓；旧 reservation facade 仍有自身兼容职责，不能从它的结果推断新成交未写 close。风险与仓位消费者按同一有效代次读取数量和待交收约束。

`resolve_close_reason` 保留为唯一领域决策 owner 和公开入口。同模块私有 helper 分别核对
股票数量与匹配状态、收集证据冲突、判断普通成交截止、处理零价交割和到期负证据。
入口维持目标校验、股票状态与数量校验、证据冲突、成交是否存在、价格与精确普通成交证据的顺序；
零价路径先处理现金交割复核，再处理股票匹配，最后检查实物交割等待窗和完整负证据。
张数、逐 lot 分配、证据 ID、原因码、公开转换及转换异常均沿用原合同；不提前转换时间或合并数量求和。

## 当前合同

### 1. 成交确认即记经济开平仓

普通非零价开平仓保留现有路径。零价期权 close 只有在 canonical 物理账户、broker
deal key、合约方向、数量、成交时刻和精确 lot 分配均通过现有校验时，由
`ledger/api.py::record_zero_price_option_close`调用 **ledger 内单一事务 owner**：在一条
`BEGIN IMMEDIATE` 写事务中依次完成 case/evidence/source claim 的既有校验与持久化、
每个目标 lot 的 `close` event/allocation、forced-full 投影和同代决策快照发布；
任一步失败则整笔回滚，成功后读回有效投影。事务步骤仅在
传入 `conn` 下运行，由该 owner 调用；不得在事务内调用会再次开启事务的
两个 public writer，也不得先提交 claim 再写 event。direct reservation 旧路径的
public facade 保留既有行为，仅新成交入口走完整原子流程。event 使用券商期权成交
时间，不使用后到的股票交收时间；`price=0` 是券商成交价，
`raw_payload.close_type="cause_pending"` 明确表示原因未定。
allocation ID 复用 `allocation_id_for(case_id, evidence_id, lot_id)`，terminal event ID
复用 `terminal_event_id_for(case_id, evidence_id, lot_id, terminal_type,
contracts_allocated)`；此时 evidence ID 是原 broker close anchor。重复 push/backfill
在同一事务中按物理账户、broker deal key 和原始 payload 校验已有 source claim、
evidence、event/allocation 与投影：完整一致时只读回原成交并返回 `skipped`；
claim 已有但缺有效经济事件的历史半成品进入 `legacy_pending_requires_review`，
不得借重放暗中补账；payload、数量或身份不一致进入 conflict。
部分成交只关闭已证实的张数，后续不同 deal 再关闭剩余量。来源内容变化、数量
不足、lot 漂移或身份冲突直接停在 review，不制造事件或部分写入。

零价成交不等于零费用。保留现有 actual/estimated/missing 费用来源；只有券商明确
给出实际零费用才视为 actual zero。事件及 source claim 保留物理账户、order ID、
source deal ID、费用来源和原始币种/汇率转换证据，供现有按账户和订单同步费用的
路径更新有效事件。开仓成交同样按现有 intake 实时入账；本方案不改变开仓归属判断。

经济平仓写入成功后，intake/Inbox 的成交结果为 `applied`；原因另以
`cause_pending` 表示。相同 push/backfill 读回为 `skipped`，不得再次写 event、
receipt 或 outbox；若原因已更正，按原 claim 读回更正后的有效状态，不能把已 void
的原 pending event 当缺失。若提交结果不明，先按 broker identity 读回，不能盲重试。

### 1.1 到期交易截止、提前复核与最终负证据门槛

`expiration_ymd` 保留合约所属市场的实际到期日期，不按北京时间的回执日期改写，也不
由下游把休市日静默滚到另一天。US/HK 标准个股实物交割期权的 registry cutoff 读取
**到期当天**的可信交易日历：全日为当地 16:00；`MORNING` 为 US 13:00、HK 12:00。
日历明确记载到期日休市时报告合约日期与日历冲突。明确的 broker cutoff 不被 registry
覆盖；旧策略未冻结到期当天日历时，继续保留其已有 cutoff，不补猜交易时段。

统一领域时序 `derive_effective_lifecycle_timing` 派生 `review_after_ms`：首次已接受零价
close 的 `received_at_ms + 15min`，沿用乱序配对窗。提前指派不再等到合约到期日才查询；
既有调度正常运行时，在首次收到后 2 小时内至少复查一次。成交时刻不能代替首次收到
证据的时刻；同一事件重放、重启继续使用已持久化的首次接收时间。
从复核时点开始，既有 collector 可以重采历史成交、订单与 fresh positions，并按原
attempt 退避继续查询。成功但尚未完成的早期观察，其 `next_attempt_at_ms` 不越过尚未到达
的最终等待门；到达门槛后的未完成观察及 provider 错误继续使用原退避预算。

持久化 v1 `settlement_deadline_ms` 继续保留为**最终无交割归因的安全等待门**及股票腿
匹配时间上界；新生成策略为**到期后首个市场交易日开盘后 2 小时**（不晚于当日收盘：HK/US
全日及 `MORNING` 半日市均为当地 11:30，HK 仅 `AFTERNOON` 午盘开市为当地 15:00）。已持久化
旧策略原文与 `timing_policy_hash` 继续不可变。它不再控制首次复核，也不表示法定股票交收
时刻或券商证据可见性的 SLA。提前查询的空结果仍为 `cause_pending`；自动
`expiration_no_settlement` 仍须等待该门槛并取得完整、冻结、匹配原 anchor 的无交割观察。
晚于首次复核的股票腿仍按原窗口接受；可信的指派/行权正证据可沿原流程更正原因。若已自动落账
`expire_close` 后，正股成交监听在 T+1 收盘前仍收到同合约的延迟正股交割单，被动拦截为
`late_settlement_conflicts_with_expire_close`（`needs_review/conflict`，不可自动重试），不增加额外
主动查询。整个 T+1 收盘前守卫窗（包括截止门前后）统一通过既有 `ledger/api.py::advance_lifecycle_case_state` 原子边界，
在同一事务保存迟到 `stock_settlement_leg` 证据（`case_id=None`，不参与终态分配），
在匹配 case 的 `conflict_evidence_ids` 引用它，并与既有原因码、证据 ID 做排序并集；持久化 `conflict` 状态、`reason_state` 及原因码，
并在同一事务发布对应代次的决策事实；不能只更新 status 而保留旧的 resolved 原因。
直接生命周期查询与可信决策快照均显示 `lifecycle_state=conflict`、`reason_state=conflict`、
`lifecycle_evidence_status=conflict`。重复送达复用已有证据及冲突状态；窗口内后续匹配交割成交
仍进入该 case 的被动守卫，不因 case 已变为 conflict 而落入普通股票成交路径。
保留原 `expire_close` 及所有经济事件和 allocation，不自动更正为指派或创建股票批次。
复核时点及原因更新均不单独授权现金、担保或股份释放。

旧 v1 策略原文和 `timing_policy_hash` 保持不可变；有效时序版本 v3 在读取时应用同一
复核和半日市规则，不覆盖策略表或经济事件。调度的 case/provider scope 包含有效时序
版本及复核输入，因此旧 `cached_local` / `next_attempt_at_ms` 会重新规划，无需等待
另一笔成交，也不会继续睡到旧最终截止。持久化决策投影仍保留原最终等待值及策略身份。

现有结构化入口为历史成交、历史订单、持仓与交易日历；没有可核验且关联到具体合约的
明确未行权凭证。零价、空备注、查询无结果、失败或部分结果均不能提前确认未行权。
明确的同账户、同合约股票交割仍沿原指派流程立即处理，不必等复查窗或最终截止。
查询路径与摄取路径共享零价事件前后 5 分钟的股票配对规则，保留最终截止上界及原交收窗口；
跨午夜时查询覆盖配对窗起点。历史成交、订单须完整，股票腿须匹配自己的明确券商自动订单。
当前富途 SDK 的原生股票历史订单不提供自动交割来源；网关注解仅覆盖零价期权到期订单，
不能据此证明股票订单来源。原生查询遇到这种股票行仍保持待确认，不把普通成交形状当作
指派凭证。直接摄取仍沿原配对与归属冲突检查处理；Call 与普通卖股竞争库存时不得自动归属。

审计复用现有记录，按账户、case 与 source evidence 关联：

| 时间 | 记录 |
| --- | --- |
| 券商零价事件时间 | `option_zero_price_close.event_time_ms` |
| OM 首次收到零价事件 | 同证据的 `received_at_ms`，来自 intake 的 `received_at_utc`；旧记录缺接收元数据时的券商时间回退不能视为实测接收时间 |
| OM 首次留存交割凭证 | 直接摄取看 `trade_lifecycle_evidence` 对应 `stock_settlement_leg` 行的 `created_at_ms`；查询摄取看首次包含该 `source_event_id` 的观察记录及其 `observed_at_ms` / 复查审计时间，重复送达不覆盖已有记录 |
| 每次复查时间 | `trade_lifecycle_attempt_audits.attempted_at_ms`，包括失败或不完整结果 |
| 最终归属写入时间 | 对应终态 `trade_events.created_at_ms`，通过 allocation 的终态 event id 关联；不可用券商成交时间代替 |

2 小时是复查窗口，不是确认未行权的超时门槛；服务停机或接口不可用不构成已完成复查的证明。

例如 PDD 到期日期为 2026-11-06：纽约当天 16:00（北京时间 11-07 05:00）截止；若首次
已接受回执为北京时间 11-07 13:21:49（纽约 11-07 00:21:49），则 13:36:49 即可开始
复核。新生成策略的最终等待门为纽约 11-09 11:30（北京时间 11-10 00:30）；两者职责不同。

公开规则依据：[富途到期日字段及市场时区](https://openapi.futunn.com/futu-api-doc/quote/get-option-expiration-date.html)、
[Cboe 个股期权交易及半日市时间](https://www.cboe.com/about/hours/us-options)、
[HKEX 股票期权规格](https://www.hkex.com.hk/Products/Listed-Derivatives/Single-Stock/Stock-Options?sc_lang=en)、
[HKEX 周权规格（附件 I，含到期半日市）](https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2024/EQD_09_24_e.pdf)。
[OIC 的 US T+1 说明](https://prd-web.optionseducation.org/news/understanding-t-1-conversion)
与 HKEX 的 HK 实股 T+2 是股票交收规则，均不规定本系统证据等待 SLA；本次没有把它们
替换成新的资金可用性或最终无交割归因政策。

### 2. 原因迟到时更正同一平仓事实

生命周期 case 和源成交唯一 claim 继续持有平仓事实。领域生命周期读模型须从
**有效**终结事件识别 `close_type=cause_pending`：这些张数已关闭，
`reason_state=cause_pending`，不能仅因 allocation 数量满额标为 `resolved`，
也不能在到期观察窗之前退回 `open`。直接读取与可信决策快照都须携带同一代次
的有效 pending event/lot/张数映射；从有效 event 与 allocation 派生并校验，
不靠已失真的 compact 数量猜原因。最小持久合同是在 lifecycle case decision fact
的 `resolution` 增加 `pending_close_contracts_by_lot`（可为空）；发布时从同事务
有效事件求和，校验每 lot 不超过已分配 `close` 张数，并纳入既有 fact hash、代次
与严格 schema 校验。由于当前 fact 校验要求精确 key 集，须提升该 fact schema，
旧版可信快照先从 canonical 事件重建，不能把缺字段解读为零。直接读模型与快照
读模型均用这张映射使 pending 张数优先于到期观察窗的 `open` 分支；映射缺失、
数量不符或代次不同则 `needs_review/conflict`，不得报告正常买卖平仓。
快照中的 reserved 数量只表示尚未进入 canonical close 的旧记录；新事件对应张数
的有效预留必须为零。读者同时遇到旧预留和新分配时按 lot/source 核对，不重复释放。

结算证据证明到期失效、指派或行权后，仅当**一份证据**能与**一个 broker close
anchor** 的全部有效 pending events/allocations 在物理账户、逐 lot 清单和总张数上
完整相等，才自动更正。沿现有 lifecycle allocation writer 在同一事务内校验 case 代次、
source claim、原 pending events/allocations、结算证据及必要股票证据。不能按当前
`remaining_contracts_by_lot` 分配：这些张数已经关闭，剩余量为零；应从待 void 的
有效 pending allocations 取得原逐 lot 张数。用现有 `correction_void_events` 能力，
void 该 anchor 的全部原 events，按相同逐 lot 张数写一份结算 evidence 对应的
确定类型 replacement events/allocations，forced-full 重放投影并读回。
replacement ID 由后到的结算 evidence ID 派生；原 broker source claim 仍只归
原 anchor，不再 claim 一次。
更正后有效平仓张数与更正前逐 lot 相等，事务内任何校验失败全部回滚。

仅有部分结算证据（例如原 4 张 pending 中证明 2 张指派），或一份证据跨多个
anchor、逐 lot 映射不清时，只记录既有结算观察/审查证据，标记 `needs_review`，
**不 void、不拆分、不改期权张数/现金/胜率**；原 4 张仍保持已平仓且原因待定。
后续若取得能完整对应单一 anchor 全部 lot 的权威证据，可重走上述自动更正。
多份部分证据自动聚合、2+2 原因拆分及费用分摊不在本轮承诺内，需独立设计和验收；不能把
部分证据当作整批原因，也不能因缺原因将仓位恢复为 open。

有效 pending close 使全部或部分张数保持原因待定；在权威 timing policy 的
`settlement_deadline_ms` 到达时（包含相等时点），生命周期从 `settlement_pending` /
`partially_resolved` 转为 `needs_review`，原因是 `settlement_evidence_deadline_elapsed`。
没有 timing policy 时，以观察起点后 72 小时作为复核兜底，原因是
`lifecycle_timing_policy_unavailable`。该转换只升级复核状态，`actionable=False`，不写
终结事件，不改变 remaining/resolved/pending 张数，不重开仓。`reason_state=cause_pending`
继续表达平仓原因未定，使后到、完整匹配原 anchor 的权威结算证据仍可按原流程更正；
已持久化的人工复核或冲突结论仍保留原优先级。conflict 不因截止时间而降级为普通复核。

更正后的期权事件仍使用原券商期权平仓时间、零成交价、物理账户、订单及 deal
身份；股票交收时间只用于股票事件和证据。保留原已确认现金及汇率转换，并以
更正时**当前有效**费用事实填入 replacement，不能从原 event 复制已过时的
estimated/missing 费用；原期权事件已有的 cash conversion 逐字段带到 replacement
并校验，不按结算时新 FX 重算。尚为 pending 的换汇不是已冻结汇率，replacement
仍保持待换汇状态。费用同步与更正均在 ledger writer 事务中按物理
账户/order ID 核对有效事件；更正时重读最新 fee fact。后到 actual 费用先归属
当前有效 event；若费用在原因之后才到，`order_fee_sync` 也必须选择这个 broker
成交锚定的 assignment/exercise/expire event，不能被现有“未执行期权成交费用为零”
或“事件含股票交收”分支跳过。期权成交费用按原 option order 身份归属，股票交收
费用仍按 stock settlement 身份归属；两者身份不能安全区分时保留 missing/review，
不能合并或双收。未执行期权的零费规则仅适用于没有 broker close anchor 的真实
未执行终结。
缺 actual 时继续
报告 missing，不把原因分类产生的零费用当成券商实际零费。已有确定原因的重复
证据幂等，证据互相冲突进入 `needs_review/conflict`，不得重开仓、重复平仓或创建
股票批次。指派股票批次仍须
独立的结算证据。没有安全 replacement 时整个事务回滚，原待定平仓继续有效。

相同合约在旧 case 全平仓后再次开仓时，后续成交须按**当前有效 lot 集合**选择
或创建 case；不能因合约/方向相同复用冻结了旧 lot 的 case。新旧 case 按物理账户、
lot 集合及成交来源隔离，旧代次不可被新一轮成交修改。

### 3. 消费者的可观察语义

`weighted_reducer.py` 明确识别 `cause_pending`：该 allocation 为 `terminated`，
资本在券商期权成交时间结束，现金计入对应币种的 terminated/total；卖出期权胜率
不增加分母或分子，并报告 `close_reason_pending`。若开平仓现金和实际费用均完整，
HKD 月收益率与年化率可计算，即使胜率和总报告仍为 partial；缺费用时只有相关
收益率继续 partial/null，明确显示 `fee_missing`。原因补齐后，胜率按最终原因重算；
收益率的成交时间、现金与资本天数不因结算时间改变。

`context_builder.py` 以 canonical `contracts_open` 为仓位数量，不把已分配事件再从
数量中减一次；仍未入账的旧 reservation 只在可信同代快照下按现有规则影响风险。
待交收约束从有效 lifecycle case/evidence 派生，**即使 lot 已全平仓、
`contracts_open=0` 也不能因 open-position 循环跳过**。Put 的归属未定与担保金额未知
分别处理：未分配 reservation 已包含在 open 投影中，不重复计数；已分配的
`pending_close` 须补回担保。数量、行权价、乘数和币种可核实时，按保存占用与完整
行权本金中的较大值继续预留，扣除后仍可计算其余可用资金。保存占用为零或已减记
不能释放待归属本金。真正缺少金额依据时，仅隐藏受影响币种的可用数字；币种未知
或缺口映射不完整时阻断账户汇总。逐币种展示和完整 CNY 汇总合同见
[资金合同 §11.2](OPTION_NOTIFICATION_EXPERIENCE_PRD.md)。Call 保留现有股份约束。

截止后进入 `needs_review` 不证明交收完成，也不单独释放担保或股份。生命周期复核
状态继续保留在 `position_lifecycle_by_lot`，包括已全平仓的 lot；资金简报可显示扣留
后的余额，并注明“PDD 归属未定，已保守扣留担保”。解除具体 case 的预留或股份
约束仍须匹配该 case、物理账户、币种/标的及交收时点的可信证据，账户总现金或
总持股变化本身不能证明释放。若消费者改用券商可用额/可用股数直接作容量上限，
须作为独立 authoritative 模式并验证不会双计。下游 auto-close、Wheel、Daily Brief、
Control 仍以同一有效投影看剩余张数，不把原因未定伪装成已确认指派或到期失效。

仅有完整券商持仓快照中某仓位消失、但没有精确平仓成交时，只能确认快照时点
已不在持仓，不能推造平仓时间、分配和收益率；保留 review/partial。

## 验证入口

- `tests/test_option_close_reason.py`：公开入口的冻结刻画覆盖完整输出、优先级、截止边界、输入转换异常和分配副本；重构前后使用逐字相同的测试文件。
- `tests/test_trades_resolver_close.py`、`tests/test_trades_lifecycle_runtime.py`：真实 resolver/生命周期 facade 的即时数量变化、原因 pending、重复及失败回滚。
- `tests/test_lifecycle_settlement_semantics.py`、`tests/test_trade_receipt_inbox_lifecycle.py`：结算、Inbox 与幂等恢复。
- `tests/test_lifecycle_review_timing.py::test_after_deadline_stock_settlement_persists_conflict_in_case_and_trusted_snapshot`：截止门后迟到交割持久化冲突，重开隔离账本后直接查询与可信快照一致，原经济事件与 allocation 不变。
- `tests/test_positions_context_builder_partial_close.py` 及绩效消费者测试：canonical 剩余量、待交收约束和原因/费用缺口分别保留。

隔离验证覆盖账户/市场/物理身份、部分成交、重复/乱序、实际零费与缺费、同合约再开平仓、完整单 anchor 更正和部分证据拒绝。历史已经接受但缺经济事件的半成品不能借重放补账；须重新盘点、预览并走授权修复。

券商 push 不保证网络或进程故障期间零延迟，backfill 仍使用原成交时间。源码及本地测试不证明历史账本修复、生产配置或运行服务状态。
