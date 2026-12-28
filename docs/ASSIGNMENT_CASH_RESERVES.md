# Futu Short Put 指派扣款独立预留与 OM Bot 通知

仅适用于 **Futu** 账户；同一物理 Futu 账户港美共享资金池，不跨物理账户或跨券商拼池。**长桥（Longbridge）** 既有逻辑保持不变。

## 1. 三桶按张互斥与资金口径

- **总资金构成**：`原币现金（cn_cash / hk_cash / us_cash，含负数）+ 聚合货基（fund_assets，展示币种计一次）+ 有效有符号 pending_asset 净额（正/零/负均算，展示币种计一次）`。聚合项绝不充当原币现金明细，也不再叠加旧逐笔在途推断。
- **扣减层次**：
  1. 先扣独立 **提现预扣（`withdrawal_reserves.sqlite3`）**；
  2. 再扣三类 **按张互斥** 的 Short Put 预留：
     - Bucket 1：未平仓 Short Put 担保（`open`）；
     - Bucket 2：到期/零价平仓待归属 Short Put 担保（`pending_attribution`）；
     - Bucket 3：已指派待扣款确认独立预留（`assigned_pending_confirmation`）；
  3. 既有已生效显式 Wheel Put 意图与当轮候选分配按原消费层处理，不叠扣。
- 正常买平、到期未指派、Short Call 指派均不进入指派扣款预留。
- 单张担保与整张可卖手数采用 `Decimal` 精确计算（例如 `strike=2.20, multiplier=100` 得精确 `220.00`，`free=220` 精确可卖 1 张）。
- **已知无 Put 占用为 `0.0`**，严格区别于**未知/不可用为 `None`**。

## 2. 独立状态库、本金/费用规则与不污染边界

- 独立 SQLite 状态库：`<runtime_root>/output_shared/state/assignment_cash_reserves.sqlite3`（与期权账本、提现预留库分离，只读路径使用 `?mode=ro`，绝不建库或写盘）。
- **本金**：严格按该单指派事件分配后的 `stock_settlement`（`shares * price`，遵守多 lot 分摊）计算，缺省回退 `contracts * multiplier * strike`；若 `stock_settlement` 存在方向/数量/价格/币种矛盾，标记 `conflict`（`ledger_fact_contradiction`），仅隔离该币种，账本修复后自动恢复。
- **费用**：仅累加同币种明确为 `FeeBasis.ACTUAL` 的已知实际费用（期权腿与正股交割费用按来源去重计一次，绝不重复扣）；费用未知时仅预留本金并显式标记 `fee_status = "unknown"`，不猜测费用、不冻结全户。
- **券商归属隔离**：同一逻辑账户下若存在明确非 Futu 券商（如长桥）的指派事件，按券商/物理 `binding` 严格剔除；绝不用市场代码（`US`/`HK`）替代券商过滤。
- **不污染边界**：绝不篡改券商现金原始值，也不污染 `stocks_by_symbol` / `portfolio_assignment_scenario` 股票集中度资产估值（估值继续基于 `cash_gross_by_currency`，仅担保覆盖扣除指派预留）。
- **暂时保守重复压低说明**：若券商余额已先扣款而人工尚未核销，核销前可用担保额会出现保守性的暂时重复压低；核销后自动复原。

## 3. 历史首次初始化、后续补录与只读保守策略

- **首次可写初始化（默认窗口）**：仅成功持久化的首次初始化可授予 `historical_exempt`。默认近期窗口为 **14 自然日**（或预计交收日 **7 自然日** 内），以及缺 `stock_settlement`、费用未知或存在矛盾的存疑项，一律进入 `pending` 集中核对；更早且证据完整的旧指派纳入初始基线豁免（支持人工恢复为 `pending`）。
- **后续补录永不豁免**：首次基线持久化后，任何新补录的活跃 Short Put 指派无论成交日期多早，一律进入 `pending`，绝不按旧日期豁免。
- **无持久基线的只读路径**：只读查询绝不写盘，也绝不按年龄自行豁免；若尚未持久化初始化，所有活跃 Short Put 指派均保守计入 `pending` 并标明 `bootstrap_status = "uninitialized_conservative"`。

## 4. 人工核销、撤销、补费冲突恢复与版本防重放

- **禁止自动释放**：超时、缓存无变化、单笔同额流水均不能自动释放指派预留；自动流程仅采集只读证据供核对。
- **双指纹与账本水位**：
  - `financial_fact_fingerprint` 仅覆盖权威账本财务事实；`evidence_fingerprint` 另含只读券商证据摘要。
  - 账本水位复用同一次持锁只读事务中读取的 `position_projection_source_state.source_generation`（涵盖原地 JSON 补费 UPDATE）与 `current_decision_input_generations.generation`，拒绝旧快照迟到覆盖，同时全库无关事件代数推进绝不误触发单笔冲突。
- **补费/更正冲突恢复**：已核销记录若因真实原地补费或合法更正导致 `financial_fact_fingerprint` 变化，自动转入 `conflict`（`post_confirm_fact_change`），保留原核销快照与新提议事实并仅隔离该币种；人工复核后执行 `recover_to_pending` 恢复为 `pending`（采用新去重金额），再正常核销。
- **版本/轮次绑定、管理员写授权与实时账本核验**：每条记录维护单调递增 `state_version` 与 `confirmation_round_id`。
  - 卡片动作与命令入口均强制校验现有管理员写授权（`enforce_trade_write_allowed`，拒绝仅具读权限的普通白名单与通配符），并在写事务提交前复核当前配置物理账户绑定与最新只读账本财务指纹（补费后尚未同步则拒写）；
  - 卡片动作绑定 `card_id`、`card_version`、每条 `(state_version, evidence_fingerprint, confirmation_round_id)`；
  - 命令入口（`/assignment-reserve <account> list|preview-confirm|preview-undo|preview-recover|preview-resolve-delivery` + `/confirm assignment-reserve <op_id>` / `/cancel assignment-reserve <op_id>`）经 `inbound.assignment_reserve` 强制两阶段带 TTL 与 HMAC 签名预览，并在确认执行前刷新实时配置/账本且支持已确认记录的幂等崩溃恢复；
  - 核销后撤销再点旧卡、旧撤销作用于新一轮确认、预览后补费变化或预览过期均被拒绝；同一 `operation_id` 同请求幂等返回原回执。
- **选择性核销**：同账户同币种合并卡片支持只确认选中的记录，未选中的记录继续保留预留。

## 5. OM Bot 独立通知节律与原卡 `PATCH` 恢复

- 按 `(account, currency)` 合并卡片与提醒；
- 提醒节律：① `initial` 首次提醒；② `evidence_changed` 关键证据或冲突变化提醒；③ `overdue_once` 超过预计交收日提醒**一次**（优先 `stock_settlement.clearing_date`，缺省按原市场交易日历 **US T+1 / HK T+2**，依据不足时不误报逾期）；④ `weekly_summary` 之后每周汇总（显式 `week_bucket` 且距上次提醒 ≥ 7 天）；
- **投递回执与在途/无 `pending` 恢复**：
  - 仅确认 `sent`（含有效 `message_id`）才推进提醒标记；永久性错误映射为 `failed` 不置位并保留同一 `idempotency_key` 重试；瞬态/超时异常及租约过期的 `send_started` 映射为 `unknown` 冻结不盲发新卡，须由管理员核实后通过 `preview-resolve-delivery`（`sent` / `failed`）手动解冻；
  - 通知路由变更时对已失效收件人/路由的旧卡标记 `route_revoked` 而不再向旧收件人 `PATCH`；即使无可用飞书路由，周期调度仍照常持久化账本基线同步；
  - 券商只读证据按单笔指派的交收日与币种隔离拉取；
  - 在途发送回执或 `PATCH` 回执落库时在 `BEGIN IMMEDIATE` 内核对实发指纹与当前 `desired_rendered_fingerprint`，并发核销时立即保留消息 ID、递增 `card_version` 并排入 `patch_pending`；
  - 周期入口 `run_assignment_cash_notifications` **优先独立扫描 `patch_pending` / `patch_unknown` 卡片并补偿 `PATCH`**，即使当前 0 条 `pending` 记录仍保证原卡最终更新为已完成并停止提醒。

## 6. 一致性门禁与边界说明

- **日报与共享容量事实**：禁止旧现金快照搭配刷新后的新持仓快照，调用方实时 `runtime_root` 始终优先于冻结上下文中的 `reserve_runtime_root`，且以 `mode=ro` 核对当前 `assignment_cash_reserves.sqlite3`、`withdrawal_reserves.sqlite3` 与实时只读账本一致性，失配或账本不可读时 fail closed（`cash_position_snapshot_mismatch`）。
- **实时查询、候选扫描、Wheel 写意图前**：均验证独立预留状态与账本一致性；Wheel 在 Phase 2 最终账本 `BEGIN IMMEDIATE` 锁内（紧邻 `append_wheel_event_once` 前）执行纯本地 `mode=ro` 重验，杜绝 Phase 1/Phase 2 竞态窗口。
- **对客文案与飞书联调边界**：本轮新增提示与卡片文案为本地待审实现，正式启用前需人工确认；飞书发送、原卡 `PATCH` 与 `card.action.trigger` 回调本轮以离线契约与替身测试验证，不触发任何真实外发。
