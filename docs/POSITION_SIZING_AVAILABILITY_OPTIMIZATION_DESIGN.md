# OM Position Sizing 可用性与可解释性优化设计方案（v3 修订稿）

> **文档状态（历史阶段性设计稿）**：本文为基于 `main@371740193`（WU-3/WU-4 之前）的 Position Sizing 可用性与可解释性优化设计稿 v3，保留供设计追溯（文中部分 `src/application/opend_market_snapshot_fetching.py` 与外置插件描述属于该历史基线）。现行权威入口见 [PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md](PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md)、[ARCHITECTURE.md](ARCHITECTURE.md) 与 [INDEX.md](INDEX.md)。
>
> **原始记录元数据**：方案设计阶段（v3，已吸收首轮独立复核 `docs/reviews/plan-review-20261231-105638.md` 与次轮复审 `docs/reviews/plan-review-20261231-111004.md` 全部意见，待 01/02/04/05 终审；未进入业务代码、测试代码、对客模板或配置实施，未触发任何生产/通知/交易/发布操作）。
> **工作树与基线**：`<repo>/.cindy-worktrees/sincere-pasteur` · 分支 `cindy/sincere-pasteur` · 基线 `main@371740193782b39d865e9e222df1904d92390647`（紧邻线上版本 `v4.6.125@09b3c842a` 之后 **2 次合并**：`fe42654cf` PR #1654 与 `371740193` PR #1656；当前工作树除本方案与复核记录外干净，经核查无同目标并发分支或工作树）。
> **前置背景与跨项目边界**：第一阶段 Mino 已在本地修复 `fetch_us_batch` deadline 重复绑定并通过验收，尚未部署上线；该修复仅消除已知的一类重复绑定故障，不能据此推断未来缺价或上游估值故障已消失。本设计仅覆盖第二阶段 **OM 独立项目** 范围内的优化方案与决策边界，不修改 Mino、不改写 PM 服务端，也不在 OM 内另造第二套估值或风控引擎。

---

## 1. 一句话核心结论

基于当前源码与测试核查，OM 的三项 Position Sizing **分项计算大部已实现**，但在 OM 独立范围内存在 **3 个可实证的真实缺口**：① `recover_position_sizing_quotes` 自 `c1d705196`（2026-11-25）起因输入格式漂移已变为**生产不可达的死路径**；② `prepare_position_sizing_evidence` 将未持有的 watchlist 标的缺价混入账户级 `warnings`，导致**单只未持有标的缺价会污染整账户净资产并抹掉全部标的的三项指标**；③ `daily_decision_brief_renderer` 完全未消费已持久化的 `concentration_unavailable_reason`，导致用户仅看到三个无解释的“暂不可用”。同时必须诚实指出：**2026-12-31 某账户因 PM `non_futu` 估值 `partial`（`价格获取异常: TypeError`）导致净资产未知的情形，在 OM 侧不能也不应伪造净资产或回退为仅富途估算**，该类真实可用率由 Mino/PM 稳定性负责，OM 侧负责可验证的真缺口修复（方案 B）与清晰原因呈现。

---

## 2. 线上现象复盘与当前代码实证核查

### 2.1 2026-12-31 现象与历史故障的精确归因

对照线索与基线源码，可逐项解释已知现象：

1. **为什么“开仓可用手数仍有数”，而“当前 / 指派后 / 再卖 1 张指派后”三项全不可用？**
   - 开仓手数（`max_new_contracts` / `covered_contracts_available`）由 `src/application/sell_put_cash.py` 与 `domain/domain/risk_capacity.py` / `domain/domain/cash_occupancy.py` 计算，仅依赖直连券商（富途/长桥）物理现金/持股、同轮 FX、预留状态与 `option_ctx`，**不依赖 `position_sizing_evidence` 也不依赖 PM `non_futu` 持仓**（注：开仓手数自身仍受直连现金/覆盖/预留约束，不能承诺在所有场景下必然有数）。
   - Position Sizing 的分母是**全账户非期权净资产 `net_assets_cny`**（直连券商现金/股票 + 开启 `portfolio.holdings.enabled=true` 时的全部非镜像 PM `non_futu` 资产 - 负债）。
   - 当账户 A 的 PM `non_futu` 返回 `status="partial"`（如美股价格查询报错 `价格获取异常: TypeError`）时，`src/application/portfolio_assignment_scenario.py:1127-1227` 将其记入 `evidence["warnings"]` 并置 `evidence["status"]="partial"`、`freshness.trust_status="partial"`；随后 `domain/domain/portfolio_assignment_scenario.py:358-466,492-564,650-654`（`_prepare_assignment_baseline`）判定 `evidence_incomplete=True`，令 `net_assets_cny=None`，由此导致三项 Position Sizing（以及 CSP 的 `max_loss_nav_pct_per_contract`“占组合”）全部为 `None`（渲染为“暂不可用”）。
   - 同轮账户 B 未受该 `non_futu` 缺价影响（或 `non_futu` 完整/合法空集完整），因此账户 B 的 `position_sizing_evidence.status=="complete"`，三项均完整展示。
2. **此前遇到的 `PM non_futu source inventory is invalid` 从何而来？**
   - 来自 `src/application/portfolio_management_contract.py:355-360`（`_validate_non_futu_inventory`）：当 PM 返回的 `broker_inventory[account].source != "sqlite"`、`brokers` 或 `account_status[i].source_rows` 不是列表、或 `account_status[i].holding_counts != scope.holding_counts[account]` 时抛出 `PortfolioManagementProtocolError("PM non_futu source inventory is invalid")`（注：其他计数不符会抛出各自对应的 protocol 错误，不能仅凭该错误反推历史原因必为旧版服务端）。
   - `collect_assignment_portfolio_evidence`（`src/application/portfolio_assignment_scenario.py:1152-1155`）捕获后将 `pm_supplement.status` 置为 `"missing"` 并把错误加入 `warnings`，导致整账户 `evidence["status"]="partial"`，净资产未知，三项全部不可用。这是正确的 fail-closed 防线（持仓清单不可靠时禁止把非富途当零）。

### 2.2 现有已实现能力盘点（避免重复造轮子与夸大增量）

核查关键模块及现行单测，OM 当前基线（`371740193`）**已经具备**以下能力：

| 能力项 | 现状与源码位置 | 已有测试证据 |
|---|---|---|
| **三项 Position Sizing 分项判定（大部已实现）** | `domain/domain/short_vol_assessment.py:51-160`（`portfolio_concentration_fields`）与 `src/application/short_vol_risk_context.py:30-40` 已按三层计算：`baseline = prepared.current`（基线净资产 $N_0$）、`existing = prepared.existing(...)`（叠加 `options_known` 与同方向存量期权得 $N_1$）、`existing.with_candidate(...)`（叠加候选 1 张得 $N_2$）。<br>• `option_ctx` 不可信（含任一行缺 `account`）或同向存量期权冲突/待结算时，**已保留“当前”**，仅隐藏“指派后”与“再卖 1 张指派后”；<br>• 缺 `net_income_cny` 时，**已保留“当前”与“指派后”**，仅隐藏“再卖 1 张指派后”；<br>• 相反方向期权、他账户、他标的期权故障已隔离；<br>• 已知非正净资产按各场景自身分母独立判断（见 §3.1）。 | `tests/test_position_sizing_flow.py::test_untrusted_option_snapshot_keeps_current_sizing_but_hides_assignment_scenarios`；`tests/test_assignment_position_sizing.py::test_candidate_sizing_only_assigns_its_own_direction`、`test_directional_sizing_preserves_same_direction_evidence_failures`、`test_directional_sizing_unknown_positions_premium_and_nonpositive_assets` |
| **休市收盘价沿用、港股午休扣时、低流动性盘口中间价** | `src/application/opend_market_snapshot_fetching.py:1379-1524`（`get_stock_valuation_quote`）、`src/application/opening_quote_evidence.py:695-892`（`stock_valuation_quote_unavailable_reason`）与 `src/application/portfolio_assignment_scenario.py:467-549`（`_read_futu_quotes`）已支持已验证休市日收盘价、港股午休有效交易龄扣除、LV1/LV2/LV3 权限下的盘中紧价差 `bid_ask_mid`（≤3%）及 `rejected_quotes` 审计记录。 | `tests/test_portfolio_assignment_application.py::test_hk_lunch_reopen_valuation_uses_lazy_calendar_and_preserves_rejected_audit_quotes`、`test_prepare_position_sizing_evidence_isolates_rejected_quotes_and_omits_false_fx_error`、`tests/test_intraday_live_book_valuation.py` |
| **同轮恢复挂载点与审计回执字段** | `prepared_portfolio_context.py:803-808` 与 `pipeline_context.py:178-183` 均在上下文准备阶段调用 `prepare_position_sizing_evidence`；`src/application/pipeline_watchlist.py:327-334` 仅在非 `experience` 且有同轮 `required_data_snapshot_batch` 时调用 `recover_position_sizing_quotes(...)`（无 batch 的直接扫描路径不调用恢复，因此 B2 必须独立于恢复工作）；恢复回执经 `short_vol_assessment.py:116` 写入 `position_sizing_quote_recovery` 并随 `opening_candidate_snapshot.json` 封存。 | `tests/test_position_sizing_flow.py::test_single_account_sizing_survives_real_decision_seal_and_brief`、`tests/test_portfolio_assignment_application.py::test_watchlist_recovers_before_capture_and_strategy` |
| **原因字段采集与 Brief 持久化、文案非噪音 Diff** | `domain/domain/short_vol_assessment.py:150-151` 已产出 `concentration_unavailable_reason` 与 `portfolio_risk_warnings`，经 `sell_put_strategy_risk.py:130-131` / `covered_call_strategy_risk.py:126-127` 与 `daily_decision_brief_service.py:2468-2485` 持久化到 `daily_decision_brief.v1`；`domain/domain/daily_decision_brief.py::diff_daily_decision_briefs` 将展示层 sizing 字段变动视为非实质变更（但若真实值恢复改变了硬限额筛选或候选集合，则属真实候选变化，见 §3.2 与 §7.2）。 | `tests/test_position_sizing_flow.py:131-138`、`tests/test_portfolio_assignment_application.py::test_pm_read_failure_survives_client_preparation_and_position_sizing` |

> **离线基线运行备注**：在本工作树使用主仓现有 `.venv/bin/python` 只读运行 `tests/test_position_sizing_flow.py`、`tests/test_assignment_position_sizing.py`、`tests/test_ordinary_candidate_copy.py` 全部通过（180 passed）；`tests/test_portfolio_assignment_application.py` 中 58 个涉及可选外置插件包 `om-pm-plugin` / `om-market-opend` 的用例因当前隔离工作树未安装外置插件而报 `ImportError: PM package is absent`，属环境隔离差异而非逻辑失败（本轮不改动环境或代码）。

### 2.3 经代码实证的 4 个真实缺口与责任归属

| 缺口编号 | 类别 | 精确代码实证 | 影响与责任归属 |
|---|---|---|---|
| **Gap 1** | **真实可用性缺陷（死路径 + 报价去重冲突）** | `src/application/portfolio_assignment_scenario.py:586-601`（`recover_position_sizing_quotes`）硬性要求 `freshness.status == "stale"`、`quotes` 中存在 `is_stale is True` 且 `warnings` 严格等于 `_dated_quote_warning(code, observed_at)`（`"<code>: Futu quote is dated (...)"`）。但自 `c1d705196`（2026-11-25）起，`_read_futu_quotes`（`467-549` 行）已完全移除 `is_stale=True` 与 `_dated_quote_warning` 产出，所有被拒/过期报价均抛 `ValueError` 后进入 `rejected_quotes` 并产出 `"<code>: Futu quote unavailable (<reason>)"`，且 `1224` 行使 `freshness.status` 停在 `"fresh"`。现有单测仅因 monkeypatch 了旧格式 `_read_futu_quotes` 返回值才通过。此外，`evidence["quotes"]` 拼接顺序（`1167-1168` 行）与领域 `_quote_map` 首条优先（`domain/domain/portfolio_assignment_scenario.py:156-186`）会导致：直连缺价后若 PM 同名旧价进入 `quotes`，后续仅追加直连恢复价会被 PM 价遮蔽。 | **责任归属：OM**（`src/application/portfolio_assignment_scenario.py`）。生产环境中，prepared 阶段瞬态过期或缺失的直连行情，即使同轮 `FrozenRequiredDataBatch` 已取得新鲜合法行情，也**永远无法触发恢复**。 |
| **Gap 2** | **真实可用性缺陷（未持有标的污染账户净资产）** | `prepare_position_sizing_evidence`（`src/application/portfolio_assignment_scenario.py:1276-1291`）把 `runtime_config["symbols"]` 全部塞进 `supplemental_codes`。当其中某只**账户当前实际未持有（直连与非镜像 PM 均为 0 股）**的 watchlist 标的在 `_read_futu_quotes` 缺价或过期时，`quote_issues` 被并入账户级 `evidence["warnings"]`（`1175,1218-1227` 行），将 `evidence["status"]` 和 `freshness.trust_status` 置为 `"partial"`；`_prepare_assignment_baseline`（`domain/domain/portfolio_assignment_scenario.py:497,565,642`）因此设 `evidence_incomplete=True`，令**整账户 `net_assets_cny=None`**。 | **责任归属：OM**（`src/application/portfolio_assignment_scenario.py` + `domain/domain/portfolio_assignment_scenario.py`）。一只未持有的 watchlist 标的缺价，会连坐摧毁账户内所有其他正常标的的三项 Position Sizing 与 CSP“占组合”，并摧毁该标的自身本可证实的 `当前 0.0%` 与无存量期权时的 `指派后 0.0%`。 |
| **Gap 3** | **跨项目不可恢复边界（PM `non_futu` 缺价/清单异常）** | `src/application/portfolio_management_contract.py:194-415` 中 `portfolio.valuation_evidence.v1` 的 `warnings` 是自由文本列表，且 PM 负责非富途资产估值（`docs/PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md` §PM scoped valuation-evidence 契约；注：现行代码清单校验为 `source == "sqlite"`）。当 PM 返回 `status="partial"`（如 2026-12-31 `价格获取异常: TypeError`）或清单校验失败（`PM non_futu source inventory is invalid`）时：1）在 HK 决策轮次中，美股等非富途标的通常根本不在 OM 同轮 `FrozenRequiredDataBatch` 或富途持仓报价中；2）即使某只股票巧合同名，现有 `valuation_evidence.v1` 契约亦无结构化逐行缺口声明可证明 PM `partial` **仅**由该股缺价引起、不含其他基金/债券/FX/未知券商缺口。 | **责任归属：Mino + PM 负责上游真实可用率**（第一阶段已修 Mino `fetch_us_batch`）；**OM 必须坚持 fail-closed**，禁止凭自由文本猜测放行、禁止把非富途当零、禁止仅用富途持仓算净资产、禁止在 OM 另造第二套非富途估值链路。 |
| **Gap 4** | **可解释性与可观测性缺口** | `daily_decision_brief_service.py:2468-2485` 已把 `concentration_unavailable_reason` 写入每个候选的 `metrics`，但 `daily_decision_brief_renderer.py:2465-2490, 1280-1284, 2675-2676` **完全未读取该字段**；用户仅见三行“暂不可用”（与“占组合暂不可用”），既不知道是账户级原因还是单候选原因，也不知道该查 PM、行情还是期权结算。同时，`concentration_unavailable_reason` 原文包含内部码和长文本，且并非每个空值的独立原因（例如 `short_vol_assessment.py:150` 主要记录末项 `with_candidate` 路径的 `reasons`，前两项已知非正分母且末项转正时 `reasons` 可为空），必须结合各场景 NAV 与缺值形态映射，避免误导。 | **责任归属：OM**（`src/application/daily_decision_brief_renderer.py` 为主，配合 `short_vol_assessment.py` 的原因保真）。改善的是**可解释性与排查效率**，**不计入真实可用率提升**。 |

> **与 `LESSONS.md` 核对**：已对照 `LESSONS.md` 全部条目，直接相关条目为 **L001**（真实适配器穿透验收，禁止只凭旧 mock 断言）、**L003**（严禁把未知当零、严禁混淆原币/经济汇总/实际容量/预留未知、缺口必须 fail-closed）、**L004**（不混淆推荐/分支/意图/成交，不因可选能力新增隐式冻结）、**L007**（对客展示不得把不同业务事实混为同一笼统状态，须核对全部 producer 载荷并扁平化展示行防破坏 Markdown）。

---

## 3. 各指标分子、分母、依赖与不变量定义

### 3.1 指标公式与最小必要依赖（严格对齐现行 v3 语义，不改口径）

沿用现有领域契约 `CANDIDATE_POSITION_SIZING_BASIS = "directional_non_option_net_assets_before_assignment_fees.v3"`（单账户候选）与 `POSITION_SIZING_BASIS = "non_option_net_assets_before_assignment_fees.v2"`（账户指派查询），**零新口径、零第二套估值引擎**。

设账户内非期权基线净资产（指派费用前，CNY）为：
$$N_0 = \sum_{c \in \text{直连现金}} q_c \cdot \text{FX}_c + \sum_{s \in \text{直连实际持股}(q_s \neq 0)} q_s \cdot P_s \cdot \text{FX}_s + \sum_{h \in \text{非镜像 PM non-futu 非期权}(q_h \neq 0)} V_{h,\text{CNY}}$$
> **估值细则精确对齐源码**（`domain/domain/portfolio_assignment_scenario.py:518-563`）：在存在显式冻结汇率 `fx_rates_to_cny` 时，直连与非镜像 PM 的普通股票均按 `quantity * native_price * fx_rate` 统一重估，直连与 PM 的 `asset_type=="cash"` 行按 `quantity * fx_rate` 重估，其余非期权非股票资产（`fund`/`bond`/`crypto`/`mmf`/`other`）使用 PM 提供的 `market_value_cny`。直连持股缺价时绝不借用 PM 同名价（见 §6.1）。

**关键口径澄清（已知非正净资产 vs 未知证据）**：
- 在现行 v3（`domain/domain/portfolio_assignment_scenario.py:611-618,650-662,685-726` 与 `domain/domain/short_vol_assessment.py:99-119`）中，**“证据不完整（未知）”**与**“证据完整但某场景分母 $\le 0$（已知非正）”**语义严格不同：
  - **未知证据**（如 `baseline.evidence_incomplete=True`、任一实际持股缺价/缺 FX、PM `partial`）：$N_0, N_1, N_2$ 均无法确定，全部为 `None`，三项比例全 `None`。
  - **已知非正分母**：当基础证据完整时，$N_0$、$N_1$、$N_2$ 均为确定数值，且真实交割的现金与股票估值差额（如高行权价 CC 交割净增现金或权利金流入）可使三个场景净资产**跨零变号**（例如 $N_0=-100, N_1=-100, N_2=+150$，或 $N_0=+100, N_1=-100, N_2=+150$，或 $N_0=+100, N_1=+100, N_2=-50$）。现行 v3 允许每个场景**分别检验自身分母是否为正**：分母 $\le 0$ 的那一项输出比例 `None`（占比不适用），而分母 $> 0$ 的场景仍保留已知确定数值！本方案**严格沿用现行 v3 语义，不改口径**（若需改为“$N_0 \le 0$ 阻断后续全部场景”，属口径变更，须另行单独决策）。

| 展示指标 | 字段名 | 分子 | 分母 | 最小必要依赖（证据完整前提 + 自身分母正值） | 哪些缺口**不应**阻断本项 |
|---|---|---|---|---|---|
| **当前** | `symbol_concentration_current` | 目标标的全账户非期权持股价值 $S_0(\text{sym})$（直连 + 非镜像 PM 均证实 0 股时为 `0`，**无需该标的现价**） | $N_0$（须 $N_0$ 已知且 $> 0$） | 1. 账户直连券商身份、现金快照（长桥还需 `cash_valuation`）、完整持股快照有效；<br>2. 所有**实际持有（$q \neq 0$）**股票（含直连与非镜像 PM）有合法报价与 FX，所有非零现金有合法 FX，其余非镜像 PM 资产市值完整；<br>3. 若 `portfolio.holdings.enabled=true`，PM `non_futu` 须 `complete/fresh/trusted` 且清单计数完整（合法空集允许为 0）；<br>4. $N_0 > 0$。 | • `option_ctx` 不可用/不可信；<br>• 存量期权 `state_warning`/冲突/待结算；<br>• 候选 `net_income_cny` 缺失；<br>• **证实未持有 watchlist 标的**（含目标标的自身未持有时）的现价缺失。 |
| **存量指派后** | `symbol_concentration_after_existing_assignments` | $S_1 = S_0(\text{sym}) + \Delta Q_{\text{ex}} \cdot P_{\text{sym}} \cdot \text{FX}_{\text{sym}}$ | $N_1 = N_0 + \Delta Q_{\text{ex}} \cdot P_{\text{sym}} \cdot \text{FX}_{\text{sym}} + \Delta C_{\text{ex,CNY}}$（须 $N_1$ 已知且 $> 0$） | 1. $N_0$ 证据完整（即使 $N_0 \le 0$，只要 $N_0$ 已知且交割后 $N_1 > 0$，v3 仍可算 $w_1$）；<br>2. `option_ctx.context_status=="available"`、`decision_snapshot_status=="trusted"` 且每条期权行具备有效 `account`；<br>3. **仅当**本账户该标的同方向存在未平 short 期权（$\ge 1$ 笔）时，要求这些期权要素完整、无冲突/待结算、对应券商有终局基线，且需要 $P_{\text{sym}}$ 与 $\text{FX}_{\text{sym}}$；若经可信账本证实同方向 0 笔存量期权，则 $S_1=S_0, N_1=N_0$（不额外要求 $P_{\text{sym}}$）。 | • 相反方向期权故障（CSP 不受 CC 故障影响，反之亦然）；<br>• 他账户/他标的期权故障；<br>• 候选 `net_income_cny` 缺失；<br>• 同方向 0 存量且证实未持有目标股时，目标股现价缺失。 |
| **再卖 1 张指派后** | `symbol_concentration_after` | $S_2 = S_1 + \Delta Q_{\text{cand}} \cdot P_{\text{sym}} \cdot \text{FX}_{\text{sym}}$ | $N_2 = N_1 + \Delta Q_{\text{cand}} \cdot P_{\text{sym}} \cdot \text{FX}_{\text{sym}} + \Delta C_{\text{cand,CNY}} + \text{Prem}_{\text{cand,CNY}}$（须 $N_2$ 已知且 $> 0$） | 1. $N_0$ 与存量指派证据完整（即使 $N_0 \le 0$ 或 $N_1 \le 0$，只要 $N_2$ 已知且 $> 0$，v3 仍可算 $w_2$）；<br>2. 候选 `strike`、`multiplier`、`currency`、`broker` 终局基线及 `net_income_cny` 完整；<br>3. **必选**目标标的合法现价 $P_{\text{sym}}$ 与 $\text{FX}_{\text{sym}}$（即使当前 0 持股且 0 存量期权，因假设再卖 1 张交割涉及新股估值）；<br>4. $N_2 > 0$。 | • 相反方向/他标的/他账户期权故障；<br>• 其他**证实未持有** watchlist 标的缺价。 |
| **单张最大亏损占组合（CSP 关联项）** | `max_loss_nav_pct_per_contract` | `max_loss_per_contract_cny`（$>0$ 且有限） | $N_0$（`portfolio_nav_cny`，已知且 $> 0$ 有限） | 与“当前”共享 $N_0 > 0$ 依赖 + `max_loss_per_contract_cny` 有效。 | 同“当前”（修复 Gap 1/2 后同步受益，公式不变）。 |

### 3.2 不可突破的正确性与安全红线（Hard Invariants）

1. **禁止将未知视为零、禁止降级为仅券商持仓计算**：
   - 当真实净资产 $N_0$ 不明——包括任一**实际持有**股票缺价/过期/停牌、PM `non_futu` 已启用但读失败/清单无效/`partial`（含未知券商、未支持负仓位、任一非富途持仓缺价或 FX 失效）、直连现金/持仓快照过期或身份错配、长桥缺 `cash_valuation`、任一必要非零币种缺 FX、存在未知负债——**必须**输出 `portfolio_nav_cny=None`，三项 Position Sizing 与 CSP“占组合”全部留空（`暂不可用`）。
   - **区分“经证实无持仓（0）”与“持仓未知（None）”**：
     - 直连完整持仓快照中无某标的 +（若启用 PM）PM 完整 `non_futu` 清单去镜像后亦无该标的 $\implies$ **证实 0 股**，允许 `当前 = 0.0%`；
     - 启用 PM 但 PM 失败/清单校验失败/`partial` $\implies$ **非富途持仓未知**，绝不允许把非富途视为 0 股或 0 元。
2. **严禁跨账户、跨币种混算**：
   - 账户 A 的持仓/PM 状态绝不串联污染或替代账户 B；同账户不同币种按冻结同批次 `fx_rates_to_cny` 统一折算 CNY，任一涉及币种缺 FX 立即 fail-closed，不静默忽略外币持仓或外币负现金。
   - **同轮市场行情批次的共享归属边界**：`FrozenRequiredDataBatch` 本身是按 `(run_id, symbol)` 共享的市场行情证据（回执不携带 account），账户绑定来自调用方 `portfolio_ctx` 与 `evidence.scope.accounts == [account]`。因此“多账户合法共享同一 run 同路由的新鲜市场行情”是允许的，而“将账户 B 的 `portfolio_ctx` 或 `evidence` 错绑到账户 A”必须严格拒绝。
3. **风控、限额、排序与开仓手数的精确边界**：
   - **不修改任何开仓手数、风控限额规则、排序规则或交易执行代码**（`sell_put_cash.py`、`risk_capacity.py`、`cash_occupancy.py`、`candidate_engine.py` 规则保持不变）。
   - **真实恢复值（方案 B1/B2）与历史参考值（方案 C）严格区分**：
     - **B1/B2 恢复的是经过全部前提核验的真实权威数值**，写入 `symbol_concentration_*` / `portfolio_nav_cny` / `total_short_put_concentration_after` 后，若账户配置了集中度硬限额（`max_symbol_concentration_after` / `max_total_short_put_concentration_after`）或 `concentration_first` 排序，该真实值**应当且必须**按既有 `candidate_engine.py:1420-1474,1661-1707,2035-2059` 规则生效（例如原缺值被 `risk_concentration_evidence_unavailable` 拒收，恢复为 19% 时通过 20% 上限、恢复为 21% 时触发 `risk_symbol_concentration_cap`，与等价原生完整输入结果完全一致；由此引起的真实候选集变化属于正常策略输出，而非误报）。
     - **B3（仅解释文案）绝不改变**候选筛选、限额、排序或通知触发集合。
     - **方案 C（若未来被用户选中）的历史参考值绝不写入** `symbol_concentration_*`、`portfolio_nav_*`、`max_loss_nav_pct_per_contract` 或 `total_short_put_concentration_after`，绝不传入限额门禁、排序或下单路径。

---

## 4. 三套独立候选方案与统一维度对比

在 **正确性、真实可用性、可解释性、复杂度与风险** 四个统一维度比较以下三个面向决策的候选方案（注：方案 C 在架构上属于方案 B 的可选展示扩展，三者对应“仅解释 / 修复真实缺口并解释 / 再叠加历史参考”三档产品与工程取舍）：

### 方案 A：仅解释缺失原因（只改展示与映射，不动数据与恢复链路）

- **核心思路**：不改动 `prepared_portfolio_context`、`portfolio_assignment_scenario` 或 `short_vol_assessment` 的任何计算与恢复逻辑；仅在 `daily_decision_brief_renderer.py` 结合各场景 NAV、缺值形态与 `metrics.concentration_unavailable_reason`，输出去重、无内部码的简明中文原因说明。
- **改动范围**：仅 `daily_decision_brief_renderer.py`（及对应单测与用户确认后的文案约定）。
- **收益边界**：用户能快速理解暂不可用的原因；**真实可用率增量为 0**（明确不把文案改善算成可用率改善）。

### 方案 B（推荐 — 最佳实践）：修复 OM 真实可用性缺口 + 逐项精准判定与严格同轮复用 + 简明原因提示

- **核心思路**：基于现有已实现的三项分层计算与同轮恢复骨架，**收窄为 3 项精准、无新引擎、无新数据库的增量**：
  - **B1（盘活同轮行情恢复 + 唯一生效价，修 Gap 1）**：重构 `recover_position_sizing_quotes`，对接 `_read_futu_quotes` 现行 `rejected_quotes` 契约，拆分全局不可恢复 / 直连必需持股全成全败 / 未持有候选逐标的独立恢复三个作用域，按规范代码唯一覆盖生效报价（防 PM 同名旧价遮蔽），仅在全部可验证前提同时满足时零外部 I/O 复用同轮 `FrozenRequiredDataBatch` 报价并留存 `position_sizing_quote_recovery` 审计回执。
  - **B2（隔离证实未持有 watchlist 缺价，修 Gap 2）**：在 `collect_assignment_portfolio_evidence` 中先去镜像后明确标的四态（直连必需 / 仅 PM 持有 / 证实未持有 / 未知），仅直连必需与全局异常拉低账户基线 `evidence.status`；证实未持有 watchlist 标的缺价独立记入 `rejected_quotes` 而不污染账户 `net_assets_cny` 和其他标的；B2 独立生效，不依赖 `FrozenRequiredDataBatch` 存在（覆盖无 batch 的直接扫描路径）。
  - **B3（可解释性与后台追溯，修 Gap 4）**：复用既有字段（不新增数据库表），在渲染层同时结合三个场景 NAV、缺值形态与 `concentration_unavailable_reason` 映射无内部码中文短句；账户级共同缺口随可见候选合并展示 1 条，并在通知预算紧张时作为低优先级可选块优先省略，绝不挤出候选或破坏卡片/文本双投影一致。
- **诚实边界**：PM `non_futu` 估值 `partial`（如 2026-12-31 上游美股 `TypeError`）或 `source inventory is invalid` 时，**B 严格 fail-closed 留空并给出明确提示**，不伪造净资产、不降级为富途单边估算；因缺乏线上历史占比统计，不对线上整体可用率提升幅度作未经实测的数值承诺。

### 方案 C：在方案 B 基础上增加“带时间戳的同账户历史参考值”（仅作可选备选，默认不引入）

- **核心思路**：当本轮真实净资产不明（如 PM `non_futu` 持续故障）导致主字段必须留空时，从同账户近期历史封存的 `daily_decision_brief.v1`（`DecisionHistoryStore`，位于 `output_shared/state`）只读提取最近一次完整估值（须另行限定严格时效窗、同账户、同口径 v3、同标的/同策略/同合约或净资产口径边界，且证据不足以证明期间无成交/指派/出入金变化时必须隐藏），在独立隔离字段中以“历史参考（截至 MM-DD HH:MM，非当前估值）”展示。
- **硬隔离**：主字段 `symbol_concentration_*` / `portfolio_nav_cny` 仍严格保持 `None`（`暂不可用`），参考值绝不进入 `candidate_engine`、限额、排序或下单。
- **前提约束**：**C 仅作为备选选项呈现，未经用户明确选择，绝不默认纳入实现或功能开关**。

### 统一四维对比矩阵

| 对比维度 | 方案 A：仅解释缺失原因 | 方案 B：精准修缺口 + 严格同轮复用 + 原因解释（**推荐**） | 方案 C：方案 B + 带时间戳的历史参考（**可选备选**） |
|---|---|---|---|
| **1. 正确性** | **高**：保持既有 fail-closed；但保留了“未持有标的误杀有效净资产”的假阴性。 | **高且更准确**：保持全部 fail-closed 红线（未知绝不当零、PM `partial` 绝不硬算、直连缺价不借 PM 同名价）；消除“未持有标的连坐杀净资产”的假阴性，恢复受严格分作用域与可验证前提约束。 | **中（存在认知失真风险）**：即便后端硬隔离不进风控，非富途调仓/转账或盘中剧烈波动时，过时历史参考仍易在快速看卡决策时被误当当前仓位，且非富途期间变动在 OM 侧难以完全证实无变化。 |
| **2. 真实可用性** | **无改善（+0）**：只提升可读性，不解决 Gap 1/2。 | **可验证的定向改善（限于 OM 可控范围）**：消除 Gap 1（盘活同轮 `FrozenRequiredDataBatch` 恢复）与 Gap 2（证实未持有 watchlist 缺价不再连坐全账户）；PM `non_futu` 异常仍须留空，由 Mino/PM 治本。真实占比增幅须待上线后只读观察实测，不预先估算。 | **主字段真实可用性与 B 相同**（历史参考不计入真实可用率，仅在主字段不可用时多附带一行过时参考）。 |
| **3. 可解释性** | **高**：结合缺值形态与原因映射，去内部码、账户级去重，预算不足时优先省略可选说明。 | **高**：与 A 同等清晰的对客提示 + 后台按三态可审计（prepared / 隔离后 / 恢复后）。 | **中偏复杂**：同时展示“当前暂不可用 + 历史参考（截至…）”增加卡片行数与理解负担，挤压飞书卡片字符预算。 |
| **4. 复杂度与风险** | **极低**：仅改渲染映射与预算保护，零数据/合同风险，需确认对客文案。 | **低～中**：聚焦既有 2–4 个 owner 文件，无新估值引擎、无新数据库，回归边界明确（含双源异价、分作用域恢复、硬限额与预算裁剪）。 | **高**：需新增历史 Brief 跨轮读取、同标的/同策略/同合约/时效窗/指纹变化校验、独立参考字段契约与新对客文案；维护面与误用风险显著上升。 |

### 最佳实践推荐与不采纳理由

- **明确推荐：方案 B**。
  - 理由：在既不另造第二套估值/风控引擎、不新增数据库存储、不放松任何 fail-closed 正确性红线的前提下，收口 OM 自身已被代码实证的两类真实可用性缺陷（Gap 1 死恢复路径 + Gap 2 未持有标的连坐污染），并用既有字段解决对客原因不可见问题（Gap 4），改动聚焦于正确职责 owner。
- **为何不采纳方案 A**：放任已证实的 Gap 1（`recover_position_sizing_quotes` 生产死路径）和 Gap 2（未持有 watchlist 标的缺价连坐整账户）继续产生不必要的“暂不可用”，未解决 OM 侧可安全修复的根因。
- **为何不默认采纳方案 C**：第一阶段 Mino 修复 + 方案 B 已分别对症治理上游与 OM 两侧主要缺口；在交易决策卡片引入过时历史参考既增加跨轮状态校验复杂度，又在非富途变动未同步时带来操作误判风险。若用户明确需要，再单独立项明确同标的/同策略/同合约/时效与隐藏边界后实施。

---

## 5. 通俗举例：什么能恢复、什么仍须留空

用脱敏合成账户举例（所有账户、标的与金额均为虚构合成数据）：

### 例子 1（可恢复 — Gap 2 证实未持有标的缺价不再连坐）
- **场景**：账户 `acct_a` 持有富途现金 50 万 CNY + 富途股票 `0700.HK`（报价正常），未开启 PM（或 PM `non_futu` 完整且不含 `9992.HK`）；watchlist 配置了 `0700.HK`、`3690.HK`、`9992.HK`，其中 `9992.HK` **经证实当前 0 持股**，但在 prepared 阶段报价过期被拒。
- **优化前**：`9992.HK` 报价失败把整账户标为 `partial` $\implies$ `0700.HK`、`3690.HK`、`9992.HK` 全部三项全变“暂不可用”。
- **方案 B 后**：
  - `0700.HK`、`3690.HK`：**三项全部正常有数**（`9992.HK` 证实 0 股，不参与净资产分母）；
  - `9992.HK` 自身：`当前 0.0%`，若无存量同向期权则 `指派后 0.0%`；若同轮预取（`FrozenRequiredDataBatch`）拿到了 `9992.HK` 新鲜报价，经 B1 独立恢复后连 `再卖 1 张指派后` 也可用；若无 batch 或同轮仍无有效价，仅 `再卖 1 张指派后` 留空并附简明原因。

### 例子 2（可恢复 — Gap 1 准备期瞬态过期、同轮预取已恢复；即使他只未持有标的停牌也不阻断）
- **场景**：账户 `acct_a` 持有富途股票 `0700.HK` 100 股，prepared 阶段 `0700.HK` 刚过 300s 阈值进入 `rejected_quotes`（`underlier_quote_stale`）；同时 watchlist 中另一只未持有标的 `9988.HK` 停牌。15 秒后同轮 `FrozenRequiredDataBatch` 预取到 `0700.HK` 距今 8 秒、状态 `NORMAL`、未停牌的同路由新鲜报价，现金/持股快照与冻结 FX 均有效。
- **优化前**：`recover_position_sizing_quotes` 期待旧版 `is_stale=True` 直接跳过 $\implies$ 三项全“暂不可用”。
- **方案 B 后**：直连必需持股 `0700.HK` 独立按基线作用域恢复成功，不受未持有 `9988.HK` 停牌阻断 $\implies$ `0700.HK` 三项恢复可用，`9988.HK` 仍保持未恢复拒因与对应缺失态；即使账户同时在 PM 也持有 `0700.HK`，恢复后的同轮直连新价也会按规范代码唯一覆盖生效，不会被 PM 同名旧价遮蔽。

### 例子 3（部分可用 — 仅缺指派细节，期权不可信不阻断基线恢复）
- **场景**：账户 `acct_a` 持有 `0700.HK`（prepared 阶段瞬态过期，同轮 batch 可恢复），同时本轮 `option_ctx` 快照不可信（或账户有一笔 `0700.HK` Short Put 处于待平仓结算确认）。
- **方案 B 结果**：基线行情恢复与期权可信度解耦 $\implies$ `0700.HK` 基线恢复成功，`当前 10.0%` **恢复可用**，`指派后` 与 `再卖 1 张指派后` 因期权状态仍 **必须留空**，并按实际缺失形态与原因简明提示。

### 例子 4（必须留空 — 2026-12-31 类 PM `non_futu` 缺价或清单无效）
- **场景**：账户 `acct_a` 开启了 `portfolio.holdings.enabled=true`，非富途券商持有美股 `DEMO_US`；本轮 HK 决策时 PM `non_futu` 因上游 `TypeError` 返回 `partial`（`DEMO_US` 市值未知），或 PM 返回 `PM non_futu source inventory is invalid`。
- **方案 B 结果**：真实全账户净资产 $N_0$ 确实未知，**严禁把非富途当 0、严禁只拿富途资产当分母** $\implies$ 三项与 CSP“占组合”**全部必须留空**；若本次可见候选确实仅因 PM 缺口且开仓手数可用，在候选区合并给出 1 条简明提示，不暴露 `TypeError` 等内部码。

---

## 6. 方案 B 详细技术设计（状态机、报价归属、前提与最低改动）

### 6.1 标的四态分类与唯一生效报价规则（解决 Finding 01）

在 `collect_assignment_portfolio_evidence`（`src/application/portfolio_assignment_scenario.py`）中，先完成**直连券商与 PM 非富途去镜像**（按 `(account, normalize_broker(broker))` 排除与 `direct_bindings` 相同的 PM 镜像行，涵盖富途与长桥），再对账户内每个涉及股票规范代码（`canonical_symbol`）划分为**互不重叠、完备覆盖的 4 种持仓归属态**：

1. **`direct_required`（直连必需）**：直连持仓快照中 `quantity != 0` 的股票，或传入 `option_positions` 涉及直连券商的标的（含同时在直连和非镜像 PM 均持有的双源股票）。
   - **硬规则**：必须由 OM 直连行情（`_read_futu_quotes` 或经 B1 恢复的同轮直连 `FrozenRequiredDataBatch`）给出合法报价。**直连拒价时，绝不能借用 PM 同名报价让直连股票行通过估值！** 为确保领域层 `_prepare_assignment_baseline` 不会静默读取 PM 同名价，直连被拒的 `direct_required` 标的**不得**以 PM 报价替代其直连估值资格，且必须保留账户级 `evidence["warnings"]` 与 `evidence["status"]="partial"`，直到通过 B1 恢复为合法直连价。
2. **`pm_only_held`（仅 PM 非富途持有）**：非镜像 PM 股票持仓中 `quantity != 0` 且不在 `direct_required` 的标的（哪怕该标的也出现在 `runtime_config["symbols"]` watchlist 中）。
   - **硬规则（明确本期最小边界，杜绝跨源重估与审计悬空）**：
     - 其资产基线估值**沿用可信 PM scoped 证据**（仅当 PM 自身 `complete/fresh/trusted` 时成立）；若该标的也在 watchlist 且直连 `_read_futu_quotes` 成功，按规范代码以直连成功价唯一覆盖生效（同时服务基线与直连指派，不产生双价冲突）。
     - 若该标的在 watchlist 且直连 `_read_futu_quotes` 失败：**① 不拉低账户基线 `evidence.status`**（保留可信 PM 报价用于 $N_0$、`当前` 以及同向 0 存量时的 `指派后`，不得误杀完整基线）；**② 严格遵守 `PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md` S3，禁止借用 PM 报价充当直连期权或直连候选的指派现价**——在 `rejected_quotes` 记录 `scope="pm_only_held_direct_unquoted"`，并令领域层直连指派查价只认非 PM 直连报价，因此该标的若存在直连存量期权或作为直连候选计算 `再卖 1 张指派后` 时均保持 `None`（fail-closed）；**③ 本期明确不对 `pm_only_held_direct_unquoted` 执行 B1 同轮恢复**（避免仅因候选补价反向重估全账户 PM 持股分母并引入第三套恢复作用域），若后续确需支持再单独设计跨源全账户重估与回执契约。
3. **`verified_unheld`（证实未持有）**：直连完整持仓快照中为 0 股 **且**（PM 未启用，或 PM 已完整/可信且去镜像非富途持仓中为 0 股）**且**不在 `option_positions` 中的 watchlist 标的。
   - **硬规则**：直连取价失败仅写入 `rejected_quotes`（标注 `scope="supplemental_unheld"`），**不写入账户级 `evidence["warnings"]`**，不拉低账户 `evidence["status"]` / `freshness.trust_status`；若该未持有标的报价成功但仅缺 FX（`_read_futu_quotes` 产出 FX 告警且无拒价记录），该缺 FX 同样隔离出账户级 `warnings`，并单独记入结构化 `supplemental_quote_issues`（`{"code": ..., "reason": "fx_evidence_missing", "scope": "supplemental_unheld"}`）以供下游精准诊断与审计追溯（直连现金/实际持股若也使用该币种，已由现金/持股 FX 检查独立触发账户级 fail-closed）。
4. **`holding_unknown`（持仓归属未知）**：当直连持仓快照不完整，或启用 PM 但 PM 失败/清单非法/`partial` 时，整账户任何标的均不得判定为 `verified_unheld`；账户级 `evidence["status"]` 必为 `"partial"` 或 `"unavailable"`，三项全 `None`。

**唯一生效报价合并规则（禁止简单追加被首条遮蔽）**：
- `domain/domain/portfolio_assignment_scenario.py:156-186`（`_quote_map`）对同一规范代码**取第一条**。
- 因此，在 `collect_assignment_portfolio_evidence` 组装 `quotes` 与 `recover_position_sizing_quotes` 注入恢复报价时，均必须按 `canonical_symbol` 构造**唯一映射去重替换**（同代码以恢复后的权威直连报价替换原条目，绝不简单 append 到 PM 同名旧价之后），并用新 `quotes` 重建直连持仓行（保留非镜像 PM 行不变），最终经同一领域函数 `_prepare_assignment_baseline` 复算分母与比例，确保回执中的价格与实际参与计算的价格严格 100% 一致。
- **查询入口隔离**：`query_portfolio_assignment_scenario` 传入实际 `option_positions` 且 `supplemental_codes=()`，沿用既有券商过滤与非富途终局未知语义，不引入回归。

### 6.2 三作用域同轮行情恢复闸门与可验证前提（解决 Finding 02）

`recover_position_sizing_quotes`（`src/application/portfolio_assignment_scenario.py`）在 `pipeline_watchlist.py:327-334` 每次对整账户执行一次，必须显式划分为**三个正交作用域**，彻底解耦账户必需基线、独立未持有候选与期权账本状态：

| 作用域 | 包含内容 | 恢复裁定规则 |
|---|---|---|
| **作用域 A：账户全局不可恢复障碍** | `evidence.scope.accounts != [account]`、`run_id` 不匹配、`quotes.require_fresh is not True`、`_broker_context_error(account, context, now_utc=now)` 非空、PM `non_futu` 失败/清单无效/`partial`、全局行情路由/gateway 异常（`quote route unavailable` / `Futu quote read failed`）、基线现金或持股缺 FX、或存在无法归属到具体可恢复拒价的未知 `warnings`/`reason_codes`。 | 命中任一项 $\implies$ **账户基线绝不可恢复**（整份 `context` 原样返回，fail-closed）。 |
| **作用域 B：直连必需持股拒价集合（`direct_required`）** | `rejected_quotes` 中 `scope == "held_baseline"`（即 `direct_required` 标的）的全部被拒记录。 | **全成或全败（All-or-Nothing）**：集合内**每一只**均须属于可恢复拒因白名单且在同轮 `FrozenRequiredDataBatch` 通过全部单标的校验，**且**账户内其余未替换的**基线必需**报价在 `now` 时刻仍通过规范估值新鲜度复验（支持已验证休市日收盘价、以及携带 `session_calendar_evidence` + 新鲜 `snapshot_received_at_utc` 的港股午休合法报价，按规范 `stock_valuation_quote_unavailable_reason` 复验而非仅看原始墙钟 300s！）。全部满足时，消解对应的必需拒价告警与派生 `"partial"` 状态，使基线 `net_assets_cny` 恢复 `complete`；任一只必需持股无法恢复，则基线维持 `partial` 不变（绝不把未恢复持股当零）。 |
| **作用域 C：证实未持有候选集合（`verified_unheld`）** | `rejected_quotes` 中 `scope == "supplemental_unheld"` 的被拒标的（如 U 可补、V 停牌），**以及**在 prepared 阶段已进入 `evidence["quotes"]` 但在恢复时刻 `now` 才超龄的未持有直连报价（如 W 准备时 295s、10 秒后恢复 H 时已 305s）。（注：`scope == "pm_only_held_direct_unquoted"` 明确不进入作用域 B 或 C，本期不恢复。） | **逐标的独立成败 + 过期可选报价防漏用**：当且仅当账户基线已完整（原生完整或经作用域 B 成功恢复）时：<br>1. 对 `rejected_quotes[scope=="supplemental_unheld"]` 逐标的独立判定：通过单标的校验的标的（如 U）注入唯一生效报价并记入 `quote_recovery.recovered_scopes["supplemental_unheld"]`；未通过的（如 V 停牌或 batch 缺席）保留原拒因不变。<br>2. 对 `evidence["quotes"]` 中**未替换的未持有直连报价**（如 W），在恢复时刻 `now` 同样经规范 `stock_valuation_quote_unavailable_reason` 复验（保留合法休市收盘与港股午休交易龄）：若仍合格则保留；若已超龄失效（如 295s $\to$ 305s 且无休市/午休例外），**绝不阻断作用域 B 的 H 或同批 U**，但**绝不可把已超龄的 W 报价继续留在新快照 `quotes` 中**——若同轮 batch 恰有 W 的合格新鲜报价则按单标的前提替换并记入 `recovered_scopes["supplemental_unheld"]`，否则**从新快照 `quotes` 中剔除 W** 并在 `rejected_quotes` 追加 `scope="supplemental_unheld"`、`reject_reason="underlier_quote_stale_at_recovery"`，确保下游领域层（含可信 `option_ctx`）不会拿 305s 过期价计算 W 的存量或候选指派！ |

**期权上下文与基线恢复解耦**：
- `recover_position_sizing_quotes` **不检查也不依赖** `option_ctx` 是否可信。当 `option_ctx` 不可信但作用域 B 恢复成功时，`当前`（$w_0$）恢复可用，而 `指派后`（$w_1$）与 `再卖 1 张指派后`（$w_2$）仍由 `short_vol_assessment.py` 根据 `options_known=False` 严格留空。

**单标的可验证前提清单（同时满足全部项方允许替换该标的报价）**：
1. **可恢复拒因白名单（对齐真实 OpenD 适配器行为）**：
   - 经核查 `src/application/opend_market_snapshot_fetching.py:545-607` 与 `src/application/opening_quote_evidence.py:785-790`，OpenD `get_underlier_observations` 对每个批内代码都会构造 `OpenDUnderlierObservation`：批被 `stop_monotonic` 中断才会产出 `("observation_missing", "underlier_observation_missing")`；若单批 `get_snapshot` 超时/失败/缺行导致 `raw_price is None`，`stock_valuation_quote_unavailable_reason` 会先返回 `quote_price_invalid`。
   - 因此白名单严格定义为：
     - (a) `reject_stage == "observation_missing"` 且 `reject_reason == "underlier_observation_missing"`；
     - (b) `reject_stage in {"valuation_quote", "revalidation"}` 且 `reject_reason == "underlier_quote_stale"` 且原记录显式满足 `sec_status == "NORMAL"` 与 `suspension is False`；
     - (c) `reject_stage == "revalidation"` 且 `reject_reason == "quote_price_invalid"` **仅当** `raw_price is None` 且原记录 `fetch_diagnostics` 显式证明该代码所在快照请求因可重试/预算传输中止（`stop_reason in {"time_budget", "max_attempts", "stop_monotonic"}`）且无 `sec_status != "NORMAL"` / `suspension is True` 证据。
   - **明确禁止恢复**：停牌（`suspension is True`）、非正常证券状态（`sec_status != "NORMAL"`）、真实非正价格（`raw_price is not None and raw_price <= 0`）、币种/代码/市场不匹配、未来时间、非当前 provider 源、或任何不能确认的未知拒因。
2. **同轮验证通过的 Batch 条目**：`quotes.resolve(code, now=now)` 通过（校验 `expires_at`、receipt/payload 完整性），且 `expected_fetch_contract.fetch_binding` 的 `(source, host, port)` 与当前 `runtime_config` 解析的 `(provider.name, route.host, route.port)` 完全一致。
3. **观测契约与新鲜度复算**：`fetch_plan.underlier_observation` 满足 `schema_version == "opening_underlier_observation.v1"`、`code == underlier.code`、`market == underlier.market`、`status == "ready"`；经 `normalize_underlier_observation(..., now_utc=now)` 复算仍满足 `status == "ready"`、`sec_status == "NORMAL"`、`suspension is False`、有限正 `last_price`、`0 <= age <= 300s`。
4. **时间单调性**：若原 `rejected_quotes` 记录带有有效 `raw_observed_at_utc`，新报价 `observed_at_utc` 必须严格晚于原 `raw_observed_at_utc`。
5. **标的身份币种与冻结 FX 校验**：`OpeningUnderlierObservation` 不含 `currency` 字段，因此币种须从经核验的 `normalize_underlier(code)` 身份推导，并与原拒价记录币种、直连持仓币种（如为持股）三方一致；且 `evidence["fx_rates_to_cny"]` 中 `{currency}CNY`（CNY 恒等 1）有限且 `> 0`。
6. **不可变与精确审计留痕**：绝不原地修改入参 `context` 或磁盘上已封存的 `prepared_portfolio_context` 文件；返回新对象，用 `canonical_sha256(proof)` 生成新 `snapshot_id`，在 `quote_recovery` 中明确记录：`run_id`、`account`、`evaluated_at_utc`、`source_snapshot_id`、`recovered_scopes`（区分 `held_baseline` 恢复代码列表与 `supplemental_unheld` 恢复代码列表）、`quotes`（按规范代码唯一生效价）及逐标的 `source_receipts`（`snapshot_id`/`receipt_relpath`/`receipt_hash`/`payload_sha256`）。

> **死路径收口（见决策项 D4）**：推荐清理现行无真实生产者的 `_dated_quote_warning` / `is_stale=True` 死路径，统一以 `rejected_quotes` 为唯一恢复契约，并用真实 OpenD 适配器输出的缺行/超时/过期形态替换旧 mock 测试。

### 6.3 失败原因简明提示、双投影预算约束与后台追溯（解决 Finding 05）

#### 能否用现有字段完成？
- **对客简明提示**：可完全使用 `daily_decision_brief.v1` 既有字段（`metrics.symbol_concentration_current`、`symbol_concentration_after_existing_assignments`（或旧无 basis 时的 `symbol_concentration_after_existing_puts`）、`symbol_concentration_after`、`portfolio_nav_cny`、`portfolio_nav_after_existing_assignments_cny`、`portfolio_nav_after_candidate_assignment_cny`、`concentration_unavailable_reason`、`capacity.contracts_available`），**无需新增数据库表，不破坏 `daily_decision_brief.v1` 必选 schema**。
- **兼容性扩展说明（见决策项 D3）**：为支持 B1/B2 作用域判定与精确审计，`prepared_portfolio_context` 的 `rejected_quotes[*]` 建议追加兼容扩展字段 `scope`（枚举：`"held_baseline" | "supplemental_unheld" | "pm_only_held_direct_unquoted"`），可选增加 `supplemental_quote_issues`（记录未持有标的缺 FX 等非拒价隔离问题），并在 `quote_recovery` 追加 `recovered_scopes`（仅含 `"held_baseline"` 与 `"supplemental_unheld"` 两个代码列表）；旧归档缺该字段时按“未知/不推断”处理，绝不伪造历史分类。

#### 缺值形态 + NAV + 原因联合映射规则（避免误判与内部码泄露）

渲染层映射**禁止仅对单个字符串做无条件关键词匹配**，必须同时核对 **(三个场景比例的空/有形态, 三个场景 NAV 的正/非正/空形态, `concentration_unavailable_reason` 词条)**：

| 缺值形态与条件 | 匹配到的原因证据（须与形态一致） | 建议对客简明中文提示（**须经用户确认文案**） | 说明 |
|---|---|---|---|
| **形态 1**：三项全空 且 `portfolio_nav_cny is None`（账户净资产未知） | 命中 PM 非富途/清单类原因（`PM non_futu`/`PM non-Futu`/`portfolio-management`/`PORTFOLIO_MANAGEMENT_`/`PM holding`） | `非富途持仓估值暂不完整` | 仅当本简报全部受影响候选均为此单因 **且** 对应可见候选 `contracts_available` 有效时，才可附“不影响开仓可用手数”；否则不作该承诺。 |
| 形态 1（同上） | 命中直连现金/持仓基线类原因（`broker_cash_snapshot_unavailable`/`cash_asset_balance_unavailable`/`broker_positions_unavailable`/`Futu cash`/`Futu stock snapshot`/`Longbridge total cash`/`position_sizing_evidence_missing`/`sizing_evidence_read_failed`） | `账户现金或持仓基线暂不可用` | 不承诺开仓手数不受影响。 |
| 形态 1（同上） | 命中汇率类原因（`fx_evidence_missing`/`cash_fx_evidence_missing`） | `汇率数据暂不可用` | — |
| 形态 1（同上） | 命中持仓报价类原因（`quote_missing`/`Futu quote unavailable`/`native_price_missing`/`quote_currency_mismatch`） | `部分持仓现价暂不可用` | — |
| 形态 1（同上） | 以上多个账户级原因同时存在，或无原因/未识别原因 | `部分估值数据暂不完整` | 多因不猜测主因，旧快照无原因时不崩溃。 |
| **形态 2**：某项比例为空 且 **该项对应 NAV 已知且 $\le 0$**（含仅 `current` 空、仅 `existing` 空、仅 `after` 空或跨零组合） | 对应场景 NAV $\le 0$（即使 `concentration_unavailable_reason` 在末项转正时为空，仍以 NAV $\le 0$ 准确识别！） | `对应情景净资产非正，占比不适用` | 精准对齐 Finding 03 实证的 v3 跨零语义，绝不误报账户异常！ |
| **形态 3**：`current` 有值，后两项为空且对应 NAV 为 `None` | `assignment_positions_unavailable` | `期权持仓快照暂不可用，指派后占比暂缺` | 账户级（所有候选共享时合并一次）。 |
| 形态 3（同上） | `option_close_settlement_pending` / `option_lifecycle_conflict` / `option_state_warning` | `该标的存量期权待结算或状态待核实` | 仅限上述明确存量期权状态码，**绝不**把候选 `terminal_baseline_missing` 归入此类。 |
| 形态 3 或 **形态 4**（前两项有值，仅末项为空且 `portfolio_nav_after_candidate_assignment_cny is None`） | `terminal_baseline_missing` | `该券商终局资产基线暂缺` | 区分于存量待结算。 |
| 形态 3 或 形态 4 | `candidate_net_premium_missing`（仅末项空） | `该候选净权利金暂缺` | 精确匹配单因。 |
| 形态 3 或 形态 4 | `assignment_inputs_missing` 或其他/多因 | `指派测算要素暂缺` | 中性兜底：因 `assignment_inputs_missing` 可能源于缺现价、缺乘数、缺行权价或存量缺要素，禁止硬猜为“缺现价或权利金”。 |

> **单行扁平化与内部码隔离**：所有对客文案均来自上述受控中文短句表，绝不拼接原始 `concentration_unavailable_reason` 原文，且渲染输出经单行空白折叠（呼应 `LESSONS.md` L007），确保含换行的异常原因字符串不破坏 Markdown 结构。

#### 双投影一致与通知预算裁剪约束（对齐 `select_daily_brief_notification` 与 `_fit_blocks`）
1. **保底无说明原预算结果，零额外省略、零挤出候选**：
   - 基线代码 `daily_decision_brief_renderer.py:73-103`（`_fit_blocks`）在移除任意 `removable=True` 块（哪怕 2 字符 `aux`）时都会追加约 51 字符的 `_budget_omission(removed)` 通知，可能反而撑破预算并连带挤掉原可展示的候选卡。
   - **因此明确采用“先保底、后增量附加”机制（禁止直接把新说明塞进原 `_fit_blocks` 的 `aux` 移除队列）**：
     1. **第一步（基线保底）**：先对**不含任何新增 Position Sizing 说明**（既不含账户级公共说明，也不含单卡内附行）的原始 `blocks` / `plain_blocks` 运行既有 `_fit_blocks`（含 `max_chars` 与 `fits` 双投影回调），锁定保底结果（保留的候选卡集合、`display_evidence` 与原始 omission 通知）。
     2. **第二步（基于可见候选增量附加）**：仅针对保底结果中**实际可见且存在 Position Sizing 缺口的候选**，计算是否需要 1 条账户级公共说明（挂在候选区首个可见缺口策略段前，不绑定第 1 张可能不在子集内的候选）或单候选附行，在 `markdown` 与 `plain` 双投影同步构造候选附加版本，并重新检验 `within_budget`（同时满足 `max_chars`、双投影 `fits` 字符与块数上限）。
     3. **第三步（严格零退化回退）**：若附加后仍在预算内（不删任何保底块、不改变 `display_evidence`、不新增或改写 `_budget_omission`）则采纳附加版本；若超预算（含字符上限或块数上限）则**静默回退为第一步的精确保底结果，仅省略新增说明且不新增任何 omission 通知**！
   - 若保底结果中无可见缺口候选（含全部被基线预算裁掉或无候选场景），直接返回保底结果，绝不残留孤立说明。
   - 单候选提醒（`candidate_alert`）子集投影下，同样先按提醒子集生成保底结果，再对可见子集执行增量附加。
2. **既有 7 行紧凑候选卡与历史口径兼容**：
   - 三项均可用（或无额外候选级缺口，或预算不足回退保底）时，既有 7 行紧凑候选卡格式与 `display_evidence` 身份校验保持 100% 不变；
   - 兼容历史 v2（`symbol_concentration_after_existing_assignments`）与无 basis 旧快照（`symbol_concentration_after_existing_puts`），分别在单测中验证。

### 6.4 最低改动清单与责任归属（供批准后实施，本轮不改代码）

| 模块路径 | 责任归属 | 拟改内容（方案 B，最小必要） | 明确不改动项 |
|---|---|---|---|
| `src/application/portfolio_assignment_scenario.py` | 仓位估值证据组装与同轮行情恢复 owner | 1. B2：去镜像后实现标的四态划分（`direct_required` / `pm_only_held` / `verified_unheld` / `holding_unknown`），直连拒价禁借 PM 同名价，`pm_only_held` 直连拒价记 `pm_only_held_direct_unquoted` 且本期不恢复，将 `verified_unheld` 拒价与缺 FX（`supplemental_quote_issues`）隔离出账户级 `warnings`/`status`；<br>2. B1：实现三作用域 `recover_position_sizing_quotes`（对接 `rejected_quotes` 真实适配器拒因、按规范代码唯一覆盖生效价、复验未替换基线报价与未持有报价含休市与港股午休并将超龄未持有 W 替换或剔除出 `quotes`、与期权可信度解耦、输出含 `recovered_scopes` 的审计回执）；清理死路径 `_dated_quote_warning`（若 D4-1 获批）。 | 不增加外部行情请求数、不加新 provider、不放宽 300s/休市/盘口中间价门禁、不绕过 PM `partial`、本期不恢复 `pm_only_held` 直连拒价。 |
| `domain/domain/portfolio_assignment_scenario.py` | 纯领域净资产与指派投影 owner | 核对直连与 PM 同名股票在双源共存且直连缺价时不会借 PM 价通过直连基线校验，且 `pm_only_held` 直连缺价时不借 PM 价算直连存量/候选指派；核对已证实 0 持股无报价时 `current=0.0%`、0 同向存量时 `existing=0.0%`、有存量或加候选时 fail-closed。 | 不改净资产公式 v2/v3、不改跨零语义、不引入 I/O。 |
| `domain/domain/short_vol_assessment.py` | 候选三项浓度投影 owner | 核对 `position_sizing_quote_recovery` 审计载荷结构与多场景原因保真（不改三项计算公式与既有 basis）。 | 不改 `CANDIDATE_POSITION_SIZING_BASIS` 与数值公式。 |
| `src/application/daily_decision_brief_renderer.py` | 决策简报、双投影与通知预算渲染 owner | B3：实现“缺值形态 + 三场景 NAV + 原因”联合映射、以及“先保底原预算结果、后基于可见候选增量附加说明、超预算静默回退零额外 omission”的双投影同步机制（全部对客文案须先获用户确认）。 | 不改 `daily_decision_brief.v1` 必选 schema、不改 `diff_daily_decision_briefs`、不改既有 `_fit_blocks` 省略规则、不改开仓手数/风控排序文案。 |
| **明确不改动的模块** | — | — | `prepared_portfolio_context.py`、`pipeline_context.py`、`pipeline_watchlist.py`、`sell_put_cash.py`、`risk_capacity.py`、`cash_occupancy.py`、`candidate_engine.py`、`portfolio_management_contract.py`、Mino 仓库、生产配置。 |

---

## 7. 脱敏反例与完整验收矩阵

### 7.1 脱敏反例库（Adversarial Counterexamples）

所有反例均采用本地脱敏合成数据（账户 `acct_a` / `acct_b`，标的 `0700.HK` / `9992.HK` / `0941.HK` / `DEMO_US`，金额为虚构数值）：

1. **CE-1（PM `non_futu` 缺价绝不可降级为仅富途计算）**：`acct_a` 开启 PM，富途现金 100 万 CNY、无富途持股；PM 非富途持有 `DEMO_US` 1000 股但 PM 报 `价格获取异常: TypeError`、`status="partial"`。**预期**：`portfolio_nav_cny=None`，三项全 `None`，绝不拿 100 万 CNY 充当净资产；开仓手数仍按富途容量正常计算；仅在 PM 单因且容量有效时可附不影手数提示，绝不泄露 `TypeError`。
2. **CE-2（PM 清单非法绝不可当空持仓）**：`acct_a` 开启 PM，PM 返回 `broker_inventory.acct_a.source="feishu"`（或 `holding_counts` 失配）触发 `PM non_futu source inventory is invalid`。**预期**：`pm_supplement.status="missing"`，三项全 `None`，绝不把非富途当 0；提示“非富途持仓估值暂不完整”。
3. **CE-3（双源同名异价与 PM 独持边界 — 针对 Finding 01）**：
   - 3a（直连+PM 均持 `0700.HK`）：直连 `0700.HK` 拒价、PM 返回 `0700.HK=80`。恢复前直连持股绝不能借 `80` 放行（基线须 `partial`）；同轮直连恢复 `0700.HK=100` 后，按规范代码唯一覆盖生效，分母与比例均以 `100` 计算（绝不被 PM `80` 首条遮蔽），回执价与计算价严格一致。
   - 3b（仅 PM 持有 `DEMO_HK` 100 股 @ 80 且在 watchlist，直连未持且直连拒价；另含长桥镜像行验证）：去镜像后 `DEMO_HK` 归 `pm_only_held`（记 `scope="pm_only_held_direct_unquoted"`），**本期不触发 B1 恢复**（无论有无同轮 batch，即使 batch 含直连价 `100` 也不跨源改写全账户 80 基线分母）：另一正常标的分母按 80 保持完整；`DEMO_HK` 自身无同向存量期权时 `当前` 与 `指派后` 沿用 PM 80 基线、仅 `再卖 1 张指派后=None`；有直连同向存量期权时仅 `当前` 有数、`指派后` 与 `再卖 1 张` 均 `None`（绝不借 PM 80 算直连指派）；同账户长桥镜像行去重不重复计入，跨正负持股相抵保持符号精确，且审计反查零误报。
4. **CE-4（三作用域恢复、等待期超龄可选价剔除与拒绝边界 — 针对 Finding 02）**：
   - 4a（不可恢复拒因与污染源）：直连持股 `0700.HK` 被拒，同轮 batch 分别注入 `suspension=True`、`sec_status="HALT"`、`age=301s`、`observed_at <= rejected.raw_observed_at_utc`、`fetch_binding.port` 不匹配、`manifest.run_id != run_id`、错误上下文账户（`account="acct_b"` 而 `evidence.scope.accounts==["acct_a"]`）、真实 `raw_price=0` 拒价、或混杂 PM `partial` / 现金快照过期。**预期**：全部拒收，原样返回未恢复 `context`，`violation_count = 0`（无放行样本时错误恢复率按 §8.2 报 `N/A`）。
   - 4b（多账户合法共享同轮市场行情 vs 错账户上下文）：同 `run_id` 下 `acct_a` 与 `acct_b` 各自持有自身 `evidence.scope.accounts`，合法复用同一 `FrozenRequiredDataBatch` 中的 `0700.HK` 新鲜报价；若将 `acct_a` 的 `context` 错传 `account="acct_b"` 立即拒绝。
   - 4c（混合四标的 `H+U+V+W` + **可信 `option_ctx` 下等待期超龄 W 剔除** + 港股午休 + 期权不可信独立对照）：
     - 4c-1（**可信 `option_ctx`**，重点检验 W 300s/301s 边界）：必需持股 `H` 过期可补、未持有 `U` 可补、未持有 `V` 停牌、另一必需持股 `H_lunch` 持有有效港股午休交易龄证据（墙钟 > 300s 但交易龄 ≤ 300s）；未持有 `W` 在 prepared 阶段报价年龄 295s（已入 `quotes`、不在 `rejected_quotes`），10 秒后 H 恢复时 `W` 已 305s 且 batch 无 W 新价。**预期**：`H`、`U` 成功恢复且 `H_lunch` 复验通过，不受 `V`/`W` 阻断；`W` 从新快照 `quotes` 剔除并记 `underlier_quote_stale_at_recovery`——W 无同向存量时为 `(0.0%, 0.0%, None)`，W 有同向存量时为 `(0.0%, None, None)`（绝不用 305s 过期价算指派）；若 `W` 在 300s 边界内或具备合法港股午休资格则保留且三项可用。
     - 4c-2（**不可信 `option_ctx`**）：同上 `H` 可恢复但 `option_ctx` 不可信 $\implies$ `H` 与 `U` 的 `当前` 恢复可用，`指派后`/`再卖 1 张` 仍因 `option_ctx` 不可信留空；原 `context` 与磁盘文件零修改。
   - 4d（双必需持股缺一不可）：`acct_a` 同时持有 `0700.HK` 与 `0941.HK`，两只均 `underlier_quote_stale` 被拒，同轮 batch 仅含 `0700.HK` 而缺 `0941.HK`。**预期**：作用域 B 全成全败，基线保持 `partial`，三项全 `None`。
5. **CE-5（证实 0 持股 vs 持仓未知）**：
   - 5a：直连完整快照仅含 `0700.HK`，PM 关闭（或 PM 完整且不含 `9992.HK`），`9992.HK` 缺价且无存量期权（含无 batch 直接扫描路径）$\implies$ `9992.HK` `当前=0.0%`、`指派后=0.0%`、`再卖 1 张=None`；`0700.HK` 三项正常。
   - 5b：同上但 PM 开启且 `status="partial"`（或直连持仓快照不完整）$\implies$ 归 `holding_unknown`，全部标的均 `None`。
6. **CE-6（跨币种负现金/缺 FX 与已知非正跨零 — 针对 Finding 03）**：
   - 6a（缺 FX）：`CNY 500,000` + `USD -10,000`（负债）+ `0700.HK`（HKD），`USDCNY` 缺失、`HKDCNY` 正常 $\implies$ 未知 USD 负债使 $N_0$ 不明，三项全 `None`，提示“汇率数据暂不可用”。
   - 6b（已知非正跨零，沿用 v3）：冻结汇率 1，300 股 @ 10（=3000），CC 100 股/张、净权利金 50：
     - 现金 `-3100`、无存量、候选 strike `12` $\implies$ $(N_0,N_1,N_2)=(-100,-100,150)$，比例 `(None, None, 13.333333)`；
     - 现金 `-2900`、存量 CC strike `8`、候选 strike `12` $\implies$ $(N_0,N_1,N_2)=(100,-100,150)$，比例 `(30.0, None, 6.666667)`；
     - 现金 `-2900`、无存量、候选 strike `8` $\implies$ $(N_0,N_1,N_2)=(100,100,-50)$，比例 `(30.0, 30.0, None)`；
     - 现金 `-3000`（恰为零 $N_0=0$）$\implies$ 对应比例 `None`。
     上述四例的缺失项均按 NAV $\le 0$ 解释为“对应情景净资产非正，占比不适用”，绝不误报账户估值异常或错误归为错误恢复。
7. **CE-7（先保底后附加的紧预算双投影裁剪、历史兼容与真实恢复门禁 — 针对 Finding 05 & 06）**：
   - 7a（预算裁剪与子集对照）：经 `select_daily_brief_notification` 验证：① **202 字符紧预算反例**（两张各 100 字符可移除候选 + 2 字符分隔刚好全保留，再尝试前置 2 字符公共说明或单卡附行）$\implies$ 必须静默省略新增说明、**零额外 `_budget_omission`**，两张候选与 `display_evidence` 原样保留（同样覆盖块数上限与 `fits` 回调超限）；② **子集筛选且有剩余预算**（例如 `candidate_alert` 仅含第 2 张候选，第 1 张不在子集内但预算充足）$\implies$ 账户级公共说明跟随可见候选正常展示；③ 全部缺口候选被基线预算裁掉时，不残留孤立说明；④ 卡片与纯文本块边界及 `display_evidence` 严格一致。
   - 7b（真实恢复进入既有限额/排序）：启用 `max_symbol_concentration_after=0.20`（及 `max_total_short_put_concentration_after`、`concentration_first` 排序），对比等价原生完整输入与 B1/B2 恢复结果，覆盖限额内（19% 通过）、超限（21% 触发 `risk_symbol_concentration_cap`）、仍缺失（保持 `risk_concentration_evidence_unavailable`）、总 Put 限额与相近收益排序，断言结果与等价原生完整输入完全一致且容量事实与策略规则未变。
   - 7c（历史快照与方案 C 条件隔离）：旧版 v2（`symbol_concentration_after_existing_assignments`）与无 basis 旧快照（`symbol_concentration_after_existing_puts`）及无 `concentration_unavailable_reason` 均可正常渲染不报错；若未来启用方案 C，历史参考值绝不绕过 `max_symbol_concentration_after` 门禁。

### 7.2 完整场景验收矩阵

| 场景类别 | 用例 ID | 脱敏输入条件 | 预期：`当前` / `指派后` / `再卖1张` | 预期：对客提示、门禁与审计断言 |
|---|---|---|---|---|
| **1. 正常完整** | AC-01 | 直连基线 + 冻结 FX + 持股报价 +（若开 PM）PM `complete` + 可信 `option_ctx` | 数值 / 数值 / 数值 | 无异常提示；候选卡保持既有 7 行紧凑格式；开仓手数与限额排序不变 |
| **2. 同轮可恢复（持仓股，含双源异价与真实适配器拒因）** | AC-02 | 真实适配器产出持股 `underlier_quote_stale` / `underlier_observation_missing` / 传输超时 `raw_price=None`（及直连+PM 均持同股异价），同轮 batch 满足全部单标的前提 | 数值 / 数值 / 数值 | 按规范代码唯一覆盖生效价；`opening_candidate_snapshot` 含 `position_sizing_quote_recovery`（含 `recovered_scopes`）；与等价原生输入在限额/排序结果一致 |
| **3. 同轮可恢复（混合 `H+U+V+W`、等待期超龄 W 剔除与无 batch 直接扫描）** | AC-03 | 3a：可信 `option_ctx` 下持股 `H` + 未持有 `U` 可补 + `V` 停牌 + `W`（准备 295s $\to$ 恢复 305s，分无存量/有存量/合法午休三子例）+ `H_lunch` 港股午休；3b：无 batch 直接扫描仅未持有 `U` 缺价或仅缺 FX | 3a：`H`/`U` 恢复，`W` 305s 剔除后无存量 `(0.0%,0.0%,空)` / 有存量 `(0.0%,空,空)` / 合法午休全有数；3b：`H` 全有数，`U` 为 `0.0%`/`0.0%`/`暂不可用` | 作用域解耦，互不阻断，绝不用 305s 过期价算指派；原 `context` 零修改 |
| **4. 不可恢复（PM `partial` / 清单异常）** | AC-04 | PM `non_futu` `partial`（`价格获取异常: TypeError`）或 `source inventory is invalid` | `暂不可用` / `暂不可用` / `暂不可用` | 候选区合并 1 条“非富途持仓估值暂不完整”（无内部码；仅 PM 单因且容量有效时才可提示不影手数） |
| **5. 不可恢复（恢复前提失败）** | AC-05 | CE-4a/4d 任一拒绝条件（停牌/301s/错路由/错 run/错账户上下文/真实零价/双股缺一/混杂 PM 告警） | `暂不可用` / `暂不可用` / `暂不可用` | 原样返回未恢复 `context`，无 `quote_recovery`；`violation_count = 0`（无放行样本时错误恢复率按 §8.2 报 `N/A`） |
| **6. 只缺指派细节（含期权不可信与基线恢复并行）** | AC-06 | 基线完整（或经 B1 刚恢复），但 `option_ctx` 不可信，或存量期权 `pending_close`/`conflict`/`state_warning` | **数值** / `暂不可用` / `暂不可用` | 保留“当前”数值；按形态+原因精准提示期权快照或存量待结算（与 `terminal_baseline_missing` 区分） |
| **7. 只缺候选要素** | AC-07 | 基线完整 + 证实 0 持股（或有持股）+ 可信 `option_ctx`（0 同向存量），仅候选缺 `net_income_cny` 或缺现价/乘数 | **数值** / **数值** / `暂不可用` | 前两项保留；`candidate_net_premium_missing` 给精确提示，`assignment_inputs_missing` 给中性兜底“指派测算要素暂缺” |
| **8. 证实无持仓 vs 仅 PM 持有 vs 未知持仓** | AC-08 | 8a：证实 0 持股（含 PM 合法空集）；8b：仅 PM 持有 `DEMO_HK` @ 80 且在 watchlist 直连拒价（分有无同向存量、有无 batch 含直连价 100）；8c：直连快照不完整或 PM 失败 | 8a：`0.0%`；8b：本期不恢复，无存量 `(PM基线,PM基线,空)` / 有直连存量 `(PM基线,空,空)`，他标分母按 80 不变；8c：全 `暂不可用` | 严分四态；长桥镜像去重不重复计入；审计零误报 |
| **9. 跨账户隔离与同轮多账户共享行情** | AC-09 | 同轮 `acct_a` 缺非富途估值、`acct_b` 完整；以及两账户合法共享同 `run_id` 市场 batch 但错账户上下文被拒 | `acct_a` 全暂不可用；`acct_b` 全有数 | 两账户状态完全隔离，无串扰 |
| **10. 跨币种、负债与已知非正跨零** | AC-10 | 10a：CNY+HKD+USD 完整 FX + 负现金（$N_0>0$ 且占比 $>100\%$）；10b：缺涉额币种 FX；10c：CE-6b 跨零四例与恰为零 | 10a：正常数值；10b：全 `暂不可用`；10c：按各场景自身分母正值独立出数 | 10b 提示“汇率数据暂不可用”；10c 缺项按 NAV $\le 0$ 提示“对应情景净资产非正，占比不适用” |
| **11. 历史兼容、先保底预算裁剪、硬限额与异常** | AC-11 | 11a：旧版 v2 与无 basis 旧快照回放；11b：CE-7a 202 字符紧预算、块数上限、单卡附行降级、提醒子集有余量与双投影；11c：硬限额与 `concentration_first` 排序；11d：`sizing_evidence_read_failed` 与含换行异常原因 | 11a：兼容旧字段；11b：紧预算零额外 omission 且保底卡/身份不变；11c：与原生输入决策/排序一致；11d：全 `暂不可用` | 不崩溃、不挤出候选、不透异常名、单行扁平化 |

---

## 8. 真实可用率与错误恢复率的度量与上线后只读验证（解决 Finding 04）

严禁伪造或预估效果数字；离线验收与上线后只读观察必须以**独立可复核的最小统计单元**分别度量两个核心指标：

### 8.1 统计单元与真实可用率定义

1. **最小统计单元与覆盖范围声明**：
   - 主口径按 **`(run_id, account, market, candidate_id)`** 统计 `opening_candidate_snapshot.json` 中的全部普通 CSP/CC 封存候选决策（不再按 `symbol` 去重，避免丢弃同标的多合约差异），并显式拆分为 3 个视图：
     - `accepted_decisions`（通过承保的封存候选决策）；
     - `rejected_decisions`（被拒绝的封存候选决策，含因集中度缺口被硬限额拒绝的样本）；
     - `brief_displayed_candidates`（实际进入 `daily_decision_brief.v1` 展示的代表候选）。
   - **明确覆盖范围说明**：停用承保配置（`cfg.enabled=False`）不发射 `opening_candidate_decision`，不纳入上述决策分母，如存在需在只读报表中单列“未发射决策路径占比”，不得混入主分母。
2. **四个独立的真实可用率指标（全部以有限浮点数判定，禁止以末项替代三项完整）**：
   - `Current_Avail_Rate`：`symbol_concentration_current` 为有限数的占比；
   - `Existing_Avail_Rate`：`symbol_concentration_after_existing_assignments` 为有限数的占比；
   - `After_Avail_Rate`：`symbol_concentration_after` 为有限数的占比；
   - `All_Three_Avail_Rate`：**三项同时为有限数的交集占比**（反映真正三项齐全率，不受跨零单有末项虚增）。
   - 已知非正分母导致的合理 `None`（对应场景 NAV 已知且 $\le 0$）单列 `known_non_positive_nav_rate`，与真实数据缺失率分开统计。
3. **来源归因拆解（明确磁盘 `prepared` 已是 State 1，严禁重复计功与误把文案算作可用率）**：
   - 禁止仅凭候选行上存在 `position_sizing_quote_recovery` 计数（因为账户级回执会附着在同账户全部候选行上，会把原生完整标的误算成恢复功劳）。
   - **明确阶段归属**：磁盘上封存的 `prepared_portfolio_context` 是在 `prepare_position_sizing_evidence`（即 B2 隔离）之后落盘的，因此磁盘上的 `prepared_portfolio_context` **本身已是 State 1（B2 隔离后）**，而非隔离前原态！
   - 归因按两类口径清晰区分：
     - **三态对照重放（仅当所有被 B2 隔离的原始失败事实均完整保留在磁盘时启用）**：
       - **State 0（还原旧规则 / 隔离前）**：仅当 `prepared_portfolio_context` 同时完整保留了 `rejected_quotes[scope="supplemental_unheld"]` 与未持有缺 FX 隔离记录 `supplemental_quote_issues`（以及 `pm_only_held_direct_unquoted`）时，用旧规则重新把这些失败折算回账户级 `partial` 还原 State 0；旧归档若缺少上述字段，**严禁伪造 State 0**，自动降级为下方事件计数口径；
       - **State 1（磁盘 `prepared` / B2 隔离后）**：直接用封存 `prepared_portfolio_context` + 同轮封存期权上下文计算的结果；
       - **State 2（B2 + B1 同轮恢复后）**：经同轮 `FrozenRequiredDataBatch` 恢复后的最终结果（结合 `recovered_scopes` 区分 `held_baseline` 与 `supplemental_unheld`）。
     - **轻量非互斥事件计数口径（无需重建 State 0 时默认使用）**：只报告非互斥事件计数（发生 `held_baseline` 恢复的 run/账户数、发生 `supplemental_unheld` 隔离/恢复的标的数量），**绝不据此宣称各候选的净增益占比**。

### 8.2 错误恢复率定义与反查式独立核验（防漏检“无回执错误放行”并补齐期权输入）

1. **错误恢复率定义**：
   - **分子（`violation_count`）**：经独立反查核验，违反任一安全不变量、或应有回执却漏写回执（契约失败）的样本数；
   - **分母（`auditable_recovery_or_isolation_count`）**：经原始快照反查识别出的全部“实际发生恢复或未持有隔离放行”且全部必需源证据可核验的样本数；
   - **零样本规则**：当分母为 `0`（例如纯 PM `partial` 窗口或 AC-05 拒绝用例无任何放行样本）时，仅断言 `violation_count == 0`，错误恢复率必须报告 **`N/A (0/0)`**，禁止输出 `0%` 或产生除零错误；抽检时同时报告分子、分母与覆盖率。
   - **目标红线**：离线对抗反例与上线后已核验样本中，分子必须恒为 `0`；出现任意 1 例即视为 P0 缺陷阻断。
2. **反查式独立验真流程（5 份既有只读归档，零循环自证、零新数据库）**：
   - 对窗口内**每一轮**已核验的 `(run_id, account)`，从 5 份既有只读归档反向出发（不信任候选行自带标记）：
     1. **资产与基线归档**：核验 `prepared_portfolio_context.v1.json` 的 `payload_sha256` 与对应 `portfolio_context.<sha>.json` 内容一致；读取直连持仓、去镜像 PM 状态与持仓、原始 `rejected_quotes`、`supplemental_quote_issues`、`warnings` 与 `fx_rates_to_cny`。
     2. **期权上下文归档（独立复算后两项必选）**：核验同轮 `prepared_option_positions_context.json`（及绑定 `option_positions_context.json`）的 `run_id`、`account`、载荷摘要、`context_status`、`decision_snapshot_status` 与同方向 `assignment_positions` 原行（严格区分可信空列表 `[]`、存在同向存量与账本不可信，绝不从最终比例反推存量）。
     3. **开仓候选快照归档**：读取 `opening_candidate_snapshot.json` 中的候选契约输入（`strike`/`multiplier`/`currency`/`net_income_cny`/`broker`）、`position_sizing_quote_recovery` 回执及接受/拒绝输出；核验哪些样本**本不应放行**或**必须携带完整回执**——若最终输出了非空比例却缺少必需回执，直接计为**契约失败（计入分子）**！
     4. **同轮行情源回执归档**：对所有发生恢复的标的，从同轮 `required_data_snapshot_manifest.v1`（及对应源 receipt 文件和 payload 文件）独立重验：`run_id`、`fetch_binding` 路由、`payload_sha256`/`receipt_hash`、观测时间在 `evaluated_at_utc` 时刻满足 `0 <= age <= 300s` 且晚于被拒时间、`sec_status == "NORMAL"`、`suspension is False`、价格与回执一致；同时核验未替换的未持有报价在 `evaluated_at_utc` 未以超龄状态参与指派。
     5. **全三项独立复算与 Brief 关联核对**：
        - 对所有按 `supplemental_unheld` 隔离的标的，在原始 `holdings`（直连 + 去镜像 PM）中独立核验其实际股数严格为 `0` 且无 `holding_unknown`；对 `pm_only_held_direct_unquoted` 核验未发生跨源恢复且未借 PM 价算直连指派；
        - 用上述第 1 步资产/唯一生效报价/FX + 第 2 步同轮期权上下文 + 第 3 步候选契约输入，调用领域投影独立重算 `portfolio_nav_cny`、`portfolio_nav_after_*` 与三项比例（允许已知非正分母导致的合理 `None`，不将其误判为错误恢复），与 `opening_candidate_snapshot.json` 比对一致；
        - 在 D3-1 下，将 `opening_candidate_snapshot.json` 中已核验的接受代表候选按 `(run_id, account, market, symbol, contract_symbol)` 与 `output_shared/state/` 下 `DecisionHistoryStore` 中的 `daily_decision_brief.v1` 数值交叉核对（不要求 Brief 自身携带 `proof`）。
   - **源证据缺失与留存边界处理（不伪装通过）**：若上述任一必需源归档（包括 `prepared_option_positions_context.json`/`option_positions_context.json` 或同轮 `required_data_snapshot` receipt/payload）在观察窗口内缺失或摘要校验失败，只读脚本必须单列 **`unverifiable_count`** 与 **`audit_coverage_rate`**（先核查既有归档留存周期，不擅自新增持久化），绝不把不可核验样本算作“已通过/0 错误”。

### 8.3 离线与上线后只读验证路径

- **阶段 A — 离线验证（获批实现后，纯本地合成数据）**：
  - 覆盖 CE-1～CE-7、AC-01～AC-11 及只读审计反向单测（注入错价、漏写 `quote_recovery`、缺 `option_positions_context.json` 归档、同资产不同存量期权——1 张同向存量 vs 0 存量 vs 不可信 `option_ctx`、未持有标的仅缺 FX、缺源 manifest/receipt 文件、混合恢复、同标的多合约、已知非正跨零、空窗口 `N/A`），使用真实适配器拒价形态穿透准备、恢复、封存与渲染全链。
- **阶段 B — 上线后只读验证（需另行授权发布升级后执行，不触碰交易/通知/外部接口）**：
  - 在阿里云单机单用户线上运行 3–5 个完整 HK + US 交易日后，只读扫描 5 份既有路径：
    1. `output_runs/<run_id>/accounts/<account>/state/prepared_portfolio_context.v1.json` 及绑定 `portfolio_context.<sha>.json`；
    2. `output_runs/<run_id>/accounts/<account>/state/prepared_option_positions_context.json` 及绑定 `option_positions_context.json`；
    3. `output_runs/<run_id>/accounts/<account>/state/opening_candidate_snapshot.json`；
    4. 同轮 `required_data_snapshot` manifest 与源 receipt/payload 归档；
    5. `output_shared/state/` 下的 `DecisionHistoryStore`（`daily_decision_brief.v1`）。
  - 输出：各账户/市场三视图的四项可用率、已知非正占比、三态/事件归因分布、`unavailable_by_root_cause`、`violation_count / auditable_count`（零样本为 `N/A`）及 `unverifiable_count / audit_coverage_rate`。同时对比第一阶段 Mino 上线前后的 `pm_non_futu_partial` 桶占比，严禁混算两阶段功劳。

---

## 9. 需用户明确决策的事项

在进入任何代码实现、测试或文案修改前，请棒棒的liuxie确认以下决策项：

| 决策项 | 选项 | 推荐与说明 |
|---|---|---|
| **D1：总体方案选择** | **方案 A**（仅解释原因） / **方案 B**（修复死恢复路径 + 四态隔离未持有缺价 + 简明原因提示） / **方案 C**（方案 B + 带时间戳的历史参考） | **推荐方案 B**。注意：方案 A 若配合 D2-3（不改对客文案）将零用户可见增量；方案 C 仅在您明确希望上游故障时看旧参考时才另定同标的/同策略/同合约/时效与隐藏边界，未经选择绝不默认增加。 |
| **D2：对客文案与展示位置确认**（遵循对客文案先确认规则） | **D2-1（推荐）**：采用“先保底原预算、后对可见候选增量附加”机制——账户级共同缺口在候选区合并显示 1 条可选说明，单候选专属缺口就地附 1 行短原因；超预算时静默省略新增说明、零额外 omission、绝不挤出保底候选或改变 `display_evidence`；仅 PM 单因且手数有效时才附“不影响开仓可用手数”；<br>**D2-2**：仅在每张缺口候选下各自附短原因（同样遵守先保底后附加降级，多候选时可能重复）；<br>**D2-3**：保持现状仅显示“暂不可用”，不改任何对客文案（原因仅留后台）。 | **推荐 D2-1**。如选 D2-1，确认采用第 6.3 节受控中文短句表，绝不暴露内部码或异常类名。 |
| **D3：兼容扩展与只读审计留存边界** | **D3-1（推荐，兼容扩展、零新库）**：不新增数据库表、不改 `daily_decision_brief.v1` 必选 schema；仅在 `prepared_portfolio_context` 的 `rejected_quotes[*]` 追加兼容扩展字段 `scope`（`held_baseline` / `supplemental_unheld` / `pm_only_held_direct_unquoted`）、可选记录未持有缺 FX 的 `supplemental_quote_issues`，以及在 `quote_recovery` 追加 `recovered_scopes`（`held_baseline` / `supplemental_unheld`）；旧归档缺字段时按未知不推断；审计以 5 份既有只读归档为准，缺失源归档如实报告 `unverifiable_count` 与 `audit_coverage_rate`；<br>**D3-2**：在 D3-1 基础上另在 `daily_decision_brief.v1` 镜像轻量标记（注：仅作展示/筛选辅助，**不可替代** §8.2 的 5 份源归档独立验真）。 | **推荐 D3-1**（零新数据库、无公共 Brief 必选 schema 破坏，兼容历史归档且不牺牲审计独立性）。 |
| **D4：旧版死路径 `_dated_quote_warning` / `is_stale=True` 处理** | **D4-1（推荐）**：清理无生产者的死路径，将 `recover_position_sizing_quotes` 统一绑定现行 `rejected_quotes` 契约，并把旧 mock 单测改为真实适配器输出形态；<br>**D4-2**：短期双轨兼容旧 `is_stale=True` 与新 `rejected_quotes`。 | **推荐 D4-1**（阿里云单机单用户线上基线，清理死路径与旧 mock 假通过更安全简洁）。 |
| **D5：PM `valuation_evidence.v1` 跨项目合同演进（长期可选）** | **D5-1（推荐）**：本阶段不改 PM 合同，PM `partial` 严格 fail-closed，由第一阶段 Mino 修复治本；<br>**D5-2**：后续另立跨项目需求，为 PM `valuation_evidence.v1` 增加结构化逐行缺价契约。 | **推荐 D5-1**（先在 Mino 上线 + OM 方案 B 后用只读观察量化剩余 `pm_non_futu_partial` 占比，再决定是否需要跨项目扩展）。 |

---

## 10. 独立复核裁决与修订记录（Gateflow 追踪）

### 首轮独立复核（`docs/reviews/plan-review-20261231-105638.md`，GPT 6.3 Astra，结论 `fail`）与次轮受影响面复审（`docs/reviews/plan-review-20261231-111004.md`，结论 `fail`）

| Finding | 严重度 | 裁决 | 次轮状态 | v3 最终修订落点 |
|---|---|---|---|---|
| **01** 直连缺价与 PM 同名报价没有唯一取值规则 | 高 | `accepted` | 部分修复 | v2 解决双源异价与唯一覆盖；v3 明确 `pm_only_held` 直连拒价记 `scope="pm_only_held_direct_unquoted"` 且**本期不恢复**（保留 PM 基线、关闭直连存量/候选指派），全链贯通 §6.1/§6.2/§6.3/§6.4/CE-3b/AC-08/§8.2/D3。 |
| **02** 恢复闸门把账户必需失败与独立候选失败混在一起 | 高 | `accepted` | 部分修复 | v2 拆分三作用域与期权解耦；v3 补齐等待期超龄可选报价 `W`（准备 295s $\to$ 恢复 305s）在恢复时刻经规范策略复验后替换或从新快照 `quotes` 剔除（记 `underlier_quote_stale_at_recovery`），并新增**可信 `option_ctx`** 下的 300s/301s（无存量/有存量/合法午休）反例（CE-4c-1、AC-03）。 |
| **03** 各场景净资产跨零时验收结论与 v3 相反 | 高 | `accepted` | **已修复** | 保持 v2 已验证修订（沿用 v3 独立分母正值、NAV 判定非正、三项交集完整率）。 |
| **04** 只读统计既会重复计功也会漏掉错误放行 | 高 | `accepted` | 部分修复 | v2 修正统计单元与反查框架；v3 明确磁盘 `prepared` 已是 State 1、补齐 `supplemental_quote_issues`（未持有仅缺 FX）记录、在 §8.2/8.3 纳入既有 `prepared_option_positions_context.json` + `option_positions_context.json` 与封存候选输入独立复算全三项、缺失归档列 `unverifiable_count`、D3-1 关联核对 Brief 且 AC-05 零样本报 `N/A`。 |
| **05** 原因映射缺少作用域与预算裁剪后的展示约束 | 中 | `accepted` | 部分修复 | v2 修正联合映射与中性兜底；v3 放弃直接进 `_fit_blocks` 的 `aux` 队列，改为“先保底无说明原预算结果，再基于可见候选增量附加、超预算静默回退零额外 omission”，并用 202 字符紧预算、块数上限、单卡附行与子集有余量分别验收（§6.3、CE-7a、AC-11b、D2-1）。 |
| **06** 缺少真实恢复进入既有限额和排序的验收 | 中 | `accepted` | **已修复** | 保持 v2 已验证修订（以等价原生输入比较 CSP/CC 限额两侧、总 Put 与排序决策结果）。 |
| 事实与措辞校正 | 低 | `accepted` | **已修复** | 已完成 2 次合并校正、去未实测夸大措辞、多账户共享 batch vs 错账户上下文区分。 |

---

## 11. 阶段边界声明（设计 vs 离线验证 vs 尚未实现上线）

- **本轮已完成**：基线代码与测试实证核查、三方案架构设计与对比、首轮与次轮 GPT 6.3 Astra 独立复核（`docs/reviews/plan-review-20261231-105638.md`、`docs/reviews/plan-review-20261231-111004.md`）、全部 6 条 findings 修订（本 v3 稿），接下来提交 GPT 6.3 Astra 对剩余 4 项（01/02/04/05）做终审复核。
- **本轮仅做过的离线只读核验**：核对工作树/分支/提交历史、只读核查既有源码与设计文档、只读运行无需外置插件包的 180 条既有位置仓位单测及纯领域/内存预算合成反例验证（未修改任何业务代码、测试、配置或环境）。
- **尚未实现、尚未测试、尚未上线**：所有方案 B 拟改代码、新增回归测试、对客文案变更均**未实施**；第一阶段 Mino 修复与第二阶段 OM 优化均**未提交、未推送、未发版、未部署到生产环境**。
