# Tool & Native CLI Reference

本文说明如何通过原生 `./om` CLI 发现和安全调用 OM 的结构化能力。通用 Agent 的单一权威操作指南见仓库根目录 [`SKILL.md`](../SKILL.md)。旧外部 Tool Gateway（`./om tools` 与 `./om-agent`）已对外正式退役。

离线运行时权威：

```bash
./om --version --json
./om --schema
./om <resource> --schema
./om <resource> <action> --schema
```

源码权威：

- `src/interfaces/cli/main.py`、`src/interfaces/cli/cli_runtime.py`、`src/interfaces/cli/command_spec.py`、`src/interfaces/cli/registry.py`、`src/interfaces/cli/specs/`（原生 CLI 分派、单源命令声明与离线自描述；`schema_registry.py` 保留公共兼容入口）
- `src/application/agent_tool_registry.py`、`src/application/agent_tools/*`、`src/application/tool_execution.py`（OM 内部工具注册与执行适配层，不再对外暴露为 CLI Tool Gateway；当前仍由确定性 Control 与部分原生 CLI 处理器内部复用，目标解耦路线见 [ARCHITECTURE.md](ARCHITECTURE.md#31-原生-om-cli-与内部工具耦合)）

## 统一入口 `om`

| 入口 | 受众 | 作用 |
|---|---|---|
| `./om`（配合 `--version` / `--schema` / `--json`） | 人工操作者、外部 Agent、脚本 | 统一原生 CLI：配置、扫描、账本、候选解释、持仓建议、研究、服务与受控升级 |
| `./om bot`（兼容 `agent`、`assistant`） | 消息控制面与配置诊断 | 飞书/微信确定性斜杠命令（Control）、操作时间线/Host 诊断、Bot 配置与可选 Linux Mode B 私聊 `/prompt`（旧 `om bot run` / `eval` 与 `om_chat` 进程内模型循环已退役） |

人工任务可先运行 `./om help` 按场景查找，完整参数用 `./om <命令> --help`；外部 Agent 与脚本优先使用 `./om --schema`、`./om <resource> <action> --schema` 与 `--json`。例如 `./om symbols add YOUR_SYMBOL --strategy csp --csp-max-strike YOUR_MAX_STRIKE --json` 默认预演并返回 `source_revision.before_sha256`，确认后追加 `--apply --expected-source-sha256 <before_sha256>` 通过 YAML 配置事务重建快照。绝不应直接手工编辑生成的 `config.us.json` / `config.hk.json`。

旧 `./om tools` 与 `./om-agent` 入口已对外退役：调用 `./om tools ...` 会在任何环境发现之前离线返回退出码 `2`（`--schema` 返回 `UNKNOWN_COMMAND` JSON，`--json` / `--format json` 返回 `COMMAND_RETIRED` JSON，非 JSON 写 stderr）。`om agent` 与 `om assistant` 继续作为内置 `om bot` 的兼容别名。

### 参数、环境与输出契约

- **离线发现与隔离**：`./om --version`、`./om --version --json`、`./om --schema`、`./om <cmd> --schema` 严格离线运行，不联网、不读取 `.env` 或用户运行记录。
- **全局隔离参数**：`--json` 强制单份 JSON stdout 输出（与 `--format text` 冲突时报 `INPUT_ERROR` 退出码 `2`）；`--no-local-env-file` 跳过自动引导 `.env/options-monitor.env`（不会清除进程已有环境变量或显式 `--env-file`）；`--runtime-root` 显式绑定运行目录；`--config-yaml` / `--config-path` / `--config` 指定配置路径。
- **单用户受信代理边界**：二次确认责任交给外部 Agent，OM 只输出客观的 `side_effects` 元数据、预演影响与乐观锁（配置写用 `--expected-source-sha256`，非配置写以各命令 `--schema` 声明为准）。
- **退出码与证据判据**：命令成功为 `0`、输入或执行错误为 `2`。`om position-advice evaluate|roll-down|roll-up` 默认人工展示，追加 `--json` 或 `--format json` 输出结构化 JSON。成功、部分结果、合法空结果、范围外未搜索、插件未启用/不可用均可能退出 `0`，证据缺口保留原因；不能只凭退出码判断业务结论完整。

### 授权 SSH、Wheel CC 排障与自选预演/回读

授权 SSH 执行范式（含 255 传输失败、输出污染拒收与断线只读回读）、Wheel CC 为什么没有候选的原生 `candidates filter-explain` / `notify perception` 排障流程，以及自选标的 `--expected-source-sha256` 预演/提交/回读完整闭环，统一维护在仓库根目录 [`SKILL.md`](../SKILL.md)。

## 离线 Schema 发现

查看根 schema（完整资源清单以 `./om --schema` 为准）：

```bash
./om --schema
```

只列资源名：

```bash
./om --schema | jq -r '.resources | keys[]'
```

查看单个资源或动作的精确参数、副作用与乐观锁：

```bash
./om status --schema
./om symbols add --schema
```

每个动作 schema 声明 `side_effects`（含 `mode`、`mutating`、`default_write_behavior`、`affects`、`linkages`、`preview_supported`、`apply_flags`、`optimistic_lock`、`readback_commands` 与 `write_contract_fields`）及 `approval_model: "external"`。注意：

- `mutating=false` 或 `mode=local_write` 的物化类命令（如 `scan`、`position-advice evaluate`）不修改业务配置或账本，但可能写本地报告或缓存。
- `legacy_compat_entries` 为空数组 `[]`；`excluded_internal_tools` 明确列出仅限内置 Bot 私有的 `project_context` 与 `project_files`。
- 不要假设所有写命令都有同一套写入参数；以目标命令的 `--schema` 为准。

## 当前原生能力分类

以下分类对应 `./om --schema` 注册的原生资源，完整资源清单以 `./om --schema` 为准，具体参数以目标命令的 `--schema` 为准。

### 诊断、状态与运行

- `./om healthcheck` / `./om doctor`
- `./om config validate|build|build-bot|init|explain|get|symbol set|holdings set`
- `./om status`
- `./om scheduler status|tasks`
- `./om runs` / `./om logs`
- `./om bot timeline`
- `./om quality status`
- `./om version` / `./om version update`
- `./om receipts read`
- 内置 Bot 私有（不对外暴露）：`project_context`、`project_files`

### 候选与自选标的

- `./om scan`
- `./om candidates query|rank-explain|filter-explain`
- `./om symbols list|resolve|show|add|edit|rm`

### 收益

- `./om option-performance report`
- `./om option-positions attribution`

`./om option-performance report` 默认 `period=mtd, basis=terminated`，查询“本月已终结期权净收益”。
按期间内实际平仓、到期、指派或行权的份额选取，包含以前开仓的期权及部分平仓；
计入对应开仓收支、终结收支和实际期权费用，排除股票交割本金、股票费用及后续股票盈亏。
`terminated_option_net_income`、rows/breakdowns、胜率和收益率采用同一终结时点口径。
支持 MTD/YTD/自然月/自然年；原期间边界和账户/券商范围不变。

`basis=cashflow` 或 `/income [账户] [期间] 对账` 查询期间期权净现金流，只用于对账汇总。
该口径暂不支持标的/明细分页，不用开仓批次明细冒充期间流水。
`basis=opening_cohort` 未显式请求 v5 时保留 `option_performance.report.v4` 原开仓批次分析；显式传入 `--contract-version v5`（含 `--period`/`--month`/`--year` 快捷方式）或显式传入 `--opening-start` + `--opening-end`（可选 `--observation-date`）时启用 `option_performance.report.v5` 双时间窗口开仓批次绩效：

```bash
./om option-performance report --basis opening_cohort --opening-start 2026-12-01 --opening-end 2026-12-31 --observation-date 2027-03-31 --json
./om option-performance report --basis opening_cohort --contract-version v5 --period month --month 2026-12 --observation-date 2027-03-31 --group-by symbol --group-by strategy --json
./om option-performance report --basis opening_cohort --contract-version v5 --period year --year 2026 --observation-date 2027-03-31 --json
```

- v5 `opening_cohort` 废弃易混淆的 `option_net_cashflow` 命名，统一输出 `metadata`（含 `accounts`、`ledger_input_hash`、`data_as_of`、`coverage_cutoff_status`）、`lifecycle`、`cohort_cashflow`（`opening_*` / `subsequent_*` / `cumulative_net_cashflow`）、`cohort_income`（`realized_net_income`、`remaining_net_cashflow`、`final_net_income`）、买卖分侧 `trade_quality`、`capital_efficiency`（含单利年化与普通收益率实际分母）及预留的 10 个策略研究字段；完整查询默认返回带筛选（`--symbol`/`--leg-type`/`--strategy`）、多维数组 `--group-by` 与 `--include-rows` 的完整报告，仅显式传 `--view summary|groups|rows` / `--limit` / `--cursor` 时进入分页（`view=rows` 不与 `group_by` 混用）。
- v5 仅纳入截至 `observation_date`（`Asia/Shanghai` 当日末）之前的经济事件与有效非零外币报价（允许晚录历史报价、拒绝截止后报价；已核验身份的零金额 `zero_identity` 保留 `observed` 零值，不得用于折算非零外币本金）。
- Agent 必须按问题显式选择 `terminated` / `cashflow` / `opening_cohort` / `evaluation` 四种口径之一，不得相加或相互替代；输出必披露口径与账户清单、区间与观察截止日、金额及币种状态、完成率与证据缺口、以及是否含接股后股票损益；比较不同批次时必须披露样本量、观察时长和完成率，成熟度差异明显时不直接下优劣结论。
CLI 对应 `./om option-performance report --basis cashflow|opening_cohort`。
`schema_version`（v4 为 `option_performance.report.v4`，v5 开仓批次为 `option_performance.report.v5`）、`basis` 和 `metric_semantics` 声明口径；
每份响应只返回所选净收益/现金指标，分页延续相同口径，symbol 页不附全账户总额。
显式 HTTP 服务须返回与请求版本及口径匹配的响应；旧服务或版本/口径不匹配报错，不回退本地或替代金额。
实际日均未了结占用本金含跨期持仓，仅按已发生时间加权，不作为收益率分母。
现金保留原币，各现金指标的 CNY 总额只消费已落库 `cash_conversion.v1` 证据；不查当前汇率。
成交附带费用随成交时间入期，迟到更正重述原期间；有独立事实时间的新扣费/退款才按独立时间入期。
`actual_fee_missing` / `fee_estimated` 表示本次账本快照缺少所需实际费用证据，
不能单独证明正在同步、同步失败或重建丢失；受影响的实际净额保持不可用，不以估算补齐。
只有独立、当前的同步证据支持时才可称“手续费待同步”，失败或长期异常仍需明确保留。
输入哈希变化不能证明重建主体、丢失原因或必须重建/backfill。
`freshness.as_of` 表示统计截止，不是费用同步时间；`/income` 按此标签显示原值。
正股交易、指派/行权的股票交割现金、期权市值浮盈亏和行情刷新不属于该报告。HTTP 外层保持 v1。
纯领域离线接口及冻结证据限制见[离线合同](OPTION_CASHFLOW_OFFLINE_CONTRACT.md)。

### 持仓、现金与组合

- `option_positions_read`
- `query_cash_headroom`
- `get_portfolio_context`
- `portfolio_assignment_scenario`
- `portfolio_greeks_stress`（只读账户级组合 Greeks 1σ 归一化与 2D 压力网格；支持 `live_read` 与 `frozen_run`，对应 CLI `./om portfolio risk-grid`）

账户事实必须通过对应工具取得，保留账户、来源、币种和数据时间；不能用记忆、旧回答或自行推算补齐。
`portfolio_query`、`portfolio_pnl_bridge`、`portfolio_cash_bridge` 已退役，旧名调用返回未知工具。组合账户、持仓和现金的快捷查询由上层 Agent 在对应实例使用已安装的 Mino 分别读取：先查 `mino account list`，按 `mino holding --help`、`mino cash balance --help` 和对应 `--schema` 选择参数，再用 `--json` 取得结构化结果。OM 不转发调用，不保证旧证据字段或收益桥等价。

PM 插件仅保留出金预留/核对的 cash-flows GET，以及非富途估值的 valuation-evidence 只读 POST。后者省略范围也显式发送 `non_futu`，强验响应账户、范围、来源库存、数量与质量；非法范围在调用前拒绝。`portfolio_management.enabled` 默认关闭，`portfolio.holdings.enabled` 另外控制资产补充。

CSP 现金担保与余量使用 `query_cash_headroom`。其 `assessment.supported_claims`
复用现有现金快照、占用完整性与汇率资格；原币可用不代表 CNY 合计可用。
`query_cash_headroom` 与 `get_portfolio_context` 均要求显式非空账户，不从默认账户推断。
前者是现金余量，后者是资金/持仓上下文；都不是新合约的完整开仓批准。
`option_positions_read` 是本地账本，不单独证明券商当前仓位；`portfolio_assignment_scenario`
只模拟已有合约全部指派。`option_candidates` 的合约合格也不代表账户能卖。
没有同账户的有效完整开仓能力证据时，回答“无法判断账户能否加仓”，不能手算一个可卖张数代替。

### Wheel 生命周期

- `wheel_end`
- `wheel_call_intent`
- `wheel_call_linkage`
- `wheel_intent`
- `wheel_linkage`
- `wheel_branch_decision`
- `wheel_activation`

### Close Advice

- `close_advice_read`
- `position_advice_evaluate`：按需行情及隔离请求报告，不写账本或发送通知
- `short_put_roll_candidates`：已有单笔 short put 的向下移仓查询，按需行情及独立请求报告，不下单、不写账本、不通知
- `covered_call_roll_candidates`：有股票覆盖的单笔 short call 上移查询，扣费后净收入须严格大于零，到期不早于旧仓；不下单、不写账本、不通知
- `position_advice_read`：读取最近 Tick 的统一持仓建议，支持平仓、CC 上移、CSP 下移；不刷新行情

### 通知

- `preview_notification`：用 `account`、`market`、`date`、`revision` 选择已持久化的 Daily Brief；默认沿用最近成功内容与最近尝试，失败提示及各账户/市场的 `latest_attempt` 与查询一致。通过 canonical Daily Brief query renderer 生成只读正文；不扫描、不发送、不改变 delivery state，也不接受 legacy alert/change 文本或路径
- `notification_perception_read`
- `daily_decision_brief_read`：默认读取最近成功简报，并列返回同账户、同市场的 `latest_attempt`；较新的扫描失败在正文中明确提示，聚合查询在各 `sections` 保留该事实。指定日期或 revision 时只读对应历史；不扫描、不发送、不推进发送状态

历史 `monthly_income_report` 和 `portfolio_capital_bridge` 已移除。Research 的 collect 与 archive inventory/pull/verify 使用 `./om research` 离线研究 CLI。

## 常用原生调用

### 健康检查

```bash
./om healthcheck --config-key us --json
```

`healthcheck` 对 Ledger 只做 SQLite read-only inspection：数据库不存在时会报告
warning，但不会创建数据库、迁移 schema 或重建 projection。JSON envelope
的 `ok` 表示命令执行成功；readiness 结论以 `data.summary.ok` 为准。对应的人类
`om healthcheck` / `om doctor` 命令会在 readiness 为 false 时返回非零退出码。

`healthcheck` 传给 Futu doctor 的 `timeout_sec` 形成一次单调时钟截止时间，覆盖 OpenD 探测、重试等待及逐标的字段查询；后续阶段只使用剩余预算。超时后停止新诊断工作并关闭已创建的 SDK 资源；资源清理和其他 healthcheck 步骤不承诺在该预算内结束。

### Runtime 状态

本地 checkout：

```bash
./om status --config-key us --json
```

生产 release：

```bash
./om status --config-path /var/lib/options-monitor/config.us.json --json
```

指定 `run_id` 时，该 run 自身的 tick metrics 是通知计数权威；只有字段缺失且
shared `last_run.json.run_id` 与所选 run 相同时才会回退 shared 计数。通知明确
失败、部分失败或 unresolved duplicate risk 会进入 `summary.warning_codes`，
并令 `summary.ok=false`。

### 通知感知证据

```bash
./om --runtime-root /var/lib/options-monitor notify perception --limit 10 --json
```

root 解析顺序是显式 `--runtime-root`、`OM_RUNTIME_ROOT`、repo fallback；结果会报告
root 来源及每个 JSONL 文件的 `ok`、`missing`、`valid_empty`、`tail_only`、
`partially_corrupt` 或 `unreadable` 状态。共享审计文件超过 1 MiB 时只读最近尾部，
`tail_truncated=true`、`summary.status=partial`；历史匹配总数未知，不能解释为“没有通知事件”。

### 指派后资产分布

```bash
./om portfolio assignment-scenario --accounts lx sy --json
```

该命令必填 `--accounts`，可选 `--scenario short_put|short_call|all_short`（默认 `all_short`），
分别假设仅全部未平 short Put、仅全部未平 short Call、全部未平 short Put/Call 被指派。按账户所选券商的股票和现金作为底仓（富途经 OpenD，含 MMF；长桥走独立适配器）；
`portfolio.holdings.enabled=true` 时只补充 PM Holdings 中明确为非富途来源的资产，
PM 的富途副本及同账户已直接读取的长桥镜像不计入。OM SQLite 的 open short put/call lot 提供指派输入，
配置的行情能力提供股票及期权标的现价；PM 仅在 Holdings 开启时补充非富途资产。
启用通过 `om config holdings set` 预检 PM scoped 来源质量；查询自动纳入所请求账户的合格非富途资产，
不保存券商批准名单。来源清单缺失、不一致或 broker 无法分类时拒绝该 PM 补充，保留已核验的直接券商基线并标 `partial`。
PM 补充现金不增加直接券商期权资金覆盖；缺少同账户、同券商完整基线时，起始/终局股数、净资产及依赖权重未知。
长桥现金估值、费用及身份限制见[情景设计](PORTFOLIO_ASSIGNMENT_SCENARIO_DESIGN.md#券商与-pm-可选能力扩展2026-11-01)。
输出 `portfolio.assignment_scenario.v1`，主资金口径为 CNY，
Long Option 完全排除。命令是纯读；业务 `status=partial|unavailable` 仍可处于成功的 JSON envelope 中，调用方必须同时检查 envelope `ok` 和业务 `data.status`。

结果新增 `position_sizing`：统一以指派费用前的非期权净资产计算 `net_assets_cny` 与
`weight_of_net_assets_by_symbol`，与 CSP / CC 候选使用同一股数和现金变换。
指派明细、费用、资金覆盖、分布和 `position_sizing` 均使用所选情景的同一组合约；
未选方向不产生假设交割或费用，剩余期权市值仍不纳入报告。
CLI 使用 `./om portfolio assignment-scenario --accounts lx --scenario short_put`。
原 `distribution` 的总资产权重、费用与负债语义保留；证据缺失或净资产非正时新比例为 null。

### 查询运行历史

```bash
./om runs --limit 10 --json
./om logs --run-id <run-id> --kind tool --lines 50 --json
```

未显式传路径时，这两个命令按 `OM_RUNTIME_ROOT` 定位 `output_runs` 和 `logs`，
未配置时才回退到 repo root。

### 指定标的卖出开仓候选

`./om candidates query`（及内置 Bot 的 `option_candidates`）查询当前合约条件；历史过滤原因仍用
`./om candidates filter-explain`。查询支持 1–5 项，每项必填 `symbol` 和
`strategy`（仅 `short_put` / `short_call`）。标的接受代码别名，例如 `00700`、
`HK.00700`、`0700.HK`、`US.NVDA`；中文名称由对话层先唯一校准，不作为结构化输入。

```bash
./om candidates query --queries-json '[{"symbol":"NVDA","strategy":"short_put","max_abs_delta":0.25,"dte":[7,60]},{"symbol":"NVDA","strategy":"short_call","max_abs_delta":0.25,"dte":[7,60]}]' --json
```

可选 `strike` 为有限正数，`dte=[min,max]` 为整数闭区间，`1≤min≤max≤365`；
`max_abs_delta` 为 `[0,1]` 内的有限数字，按 `|Delta| ≤ 上限` 筛选 Put 和 Call。
同时查询两种方向时，为同一标的各提交一项 `short_put`、`short_call`，行情事实共用。
省略时继承有效配置/策略默认值；显式参数只覆盖本次查询。拒绝 null、额外字段、
字符串行权价、裸 put/call、买入/平仓策略及规范化后的重复查询。调用者不能填写
account、config_key、路径、runtime root 或 OpenD endpoint。

标的不必已加入监控配置。未配置标的使用现有策略默认值，行情路由仅复用该市场唯一的有效
OpenD endpoint；必要配置缺失或路由冲突时返回 `unable`。不要把
`symbol_config_read` 的 `found=false` 当成查询禁令，也不要为一次查询直接编辑生成的
`config.us.json` / `config.hk.json`。

结果按输入顺序给出 `results`：每项 `outcome=found/none/unable`，并独立保留
`coverage.status=complete/partial/unavailable`；`none` 只用于完整评估且无合格合约，
部分数据下找到候选仍可为 `found`。`effective_filters` 包含行权价上下界、DTE 和
`max_abs_delta` 及其 `max_abs_delta_source=request/config`；
无界端点为 null，配置不可用时整个 filters 为 null。每项最多展示 3 个候选，含合约、
到期日、行权价、Delta、参考卖价、单份净权利金、期间净收益率、年化净收益率和履约义务；`displayed/omitted`
说明展示量。候选字段 `period_net_return` 和 `annualized_net_return` 都以小数比例返回，对话中用百分比并列展示。
年化直接复用引擎结果，按 `期间净收益率 × 365 ÷ reference_dte` 计算；实时行情的 `reference_dte` 等于 `dte`，
休市参考使用报价参考日到到期日的期限。年化是估算，不代表未来一年可持续获得同样收益。
整体 `completion` 单独说明完成程度，输出超限时可将 evidence 置为 null 或压缩候选；保留候选的两项收益率字段。

仅筛合约，不检查账户现金、股票覆盖、成本底线或集中度。财报不淘汰合约，只展示查询日
至到期日内事件及 `days_before_expiry`；同日事件不判断日内先后，缺失时明确“财报信息不完整”。
参考卖价不保证成交，费用及净收益是估算。查询不写账本、配置、正式报告或通知；
既有行情缓存和共享限频记录仍可能更新，FX 查询固定 `write_cache=False`。

应用总响应预算至多 60 秒，并受 Host 剩余预算限制；超时保留已完成结果，未完成项保留原因，
在途 SDK 调用不保证硬中断。Bot 对整批市场授权后才执行，详见
[Bot 合同](BOT_DESIGN.md#指定标的卖出开仓候选)。Hermes bridge 位于其所属环境，按 OM manifest
自动发现只读工具并添加 `om_` 前缀。桥接的离线 schema/JSON 转发验收不替代真实 MCP 握手和远端部署验收。

OM 升级不会自动刷新已建立的 Hermes 会话工具清单。若旧会话没有 `om_option_candidates`，
在实际使用的 Hermes 会话执行 `/reload-mcp`，完成其确认步骤后核对工具可见；不要仅凭另一
主机或新起的桥进程能列出工具，就判定原会话已恢复。验收还应通过 MCP 调用标准查询，并
将完整返回文本解析为单个 OM JSON envelope。OpenD 控制台诊断写入 stderr，不能混入结果
stdout。

休市时按需读取富途快照，并以完整交易日历核验正股源日期属于最近有效交易日；支持收盘后、
周末、节假日及同年港股午休（跨年交易日历在午休等盘中休市时段 fail closed，半日市仍按实际
收盘时间生效），下一常规时段开市即停止沿用。`data_quality.mode=closed_market_reference`
表示“休市参考”，同时返回 `reference_date`、`underlying_observed_at` 和 `valid_until`；
`evaluated_at` 仅表示本次评估时间，不替代源时间；候选 `snapshot_received_at` 保留本次快照接收时间。
期权快照仍须在本次决策前 300 秒内取得，
bid/ask、Delta、IV 没有独立源时间，不能宣称为精确收盘价或保证成交价。

每个合约仍核验身份、乘数、最小价位、证券状态及双边报价。休市 bid 为零或报价缺失时保留
数据缺口，不以最新成交价补齐；Delta 缺失也不能判断满足上限。`none` 仍只用于完整评估后的
空结果。`dte` 按查询当天筛选；候选 `reference_dte`、年化和 term-matched RV 绑定参考行情日期，
避免跨日后仅因时间缩短而提高参考年化。财报展示区间仍从查询当天起算。
普通计划扫描不采用本查询的休市资格，继续要求实时证据。

### 候选解释

`candidate_rank_explain` 的逐行结果及 `ranked_summary` 可包含封存的 `net_delivery_tier`：基准、门槛、币种、单候选 `qualifies`、本组 `applied`、实际 `priority` 与回退原因。不能将单独达标等同于已采用档位优先；缺失组证据保持未知。`top_n` 只裁剪显示，不重算组评价。历史记录没有该字段时不按新默认补造解释。

```bash
./om candidates rank-explain --run-id <run-id> --account lx --mode put --top-n 5 --json
./om candidates filter-explain --run-id <run-id> --account lx --symbol NVDA --json
```

普通 CSP/CC 的新策略记录区分 `risk_delta`（超过上限）和 `risk_delta_unavailable`（来源、时间、数值等不可验证），保留具体原因。delta 是硬门槛，不是 rank driver；历史记录不得凭新默认补造阈值或来源。

两者读取已有 artifact，不重跑扫描；运行根路径按显式 `--runtime-root`、
`OM_RUNTIME_ROOT`、repo fallback 的顺序解析。

`./om candidates filter-explain` 还支持从通知投递证据定位轮次：`--run-selector latest_notification`
解析该账户在 `--notification-date`（ISO 日期，默认按运行时主机本地时区的今天）实际送达的
最近一次通知对应的 run；历史事件和查询日边界按各自日期的主机时区规则换算（包括夏令时），不套用今天的固定 UTC 偏移。找不到匹配通知时 fail-closed 返回 `DEPENDENCY_MISSING`
（`details.reason=no_notification_run`），不会静默回退到其他轮次。

### 扫描

```bash
./om scan --config-key us --symbols NVDA --top-n 5 --json
```

`./om scan` 会读取外部数据并物化本地报告。它不发送通知，但不是 no-write 诊断。

### 现金与持仓

```bash
./om sell-put-cash --config-key us --account lx --json
./om option-positions list --config-key us --account lx --status open --json
./om option-positions events --config-key us --account lx --position-effect close --limit 5 --paged --json
```

原生 `./om sell-put-cash` 在 `--schema` 中的 `side_effects.mode` 为 `read_with_local_cache`（默认 `write_cache=True`）：可能访问 OpenD、创建 `out_dir` 并刷新 `output_shared/state/exchange_rates_cache.json` 等本地汇率/现金缓存，不修改期权账本；若用户要求严格无落盘诊断不得当作零写入入口（仅内部 Bot 私有 `query_cash_headroom` 适配器显式传 `write_cache=False`）。

现金读取与扫描、Wheel、指派情景共用 `portfolio_context_service`：只按独立现金源时间和有效配置 `runtime.portfolio_context_ttl_sec`（缺省 900 秒，必须为正整数）决定缓存复用；`get_portfolio_context` 不再接受单独的 `ttl_sec`。

返回的 `cash_snapshot` 包含 `status`（fresh/stale/unknown）、`reason_codes`、`source_observed_at`、`evaluated_at` 和 `max_age_sec`；仅 fresh 可用于现金容量。FX 缺失影响换算值，不改变原币现金可信度。历史报告保留封存时判定，缺少原现金证据时保持不可用。

`option_positions_read` 不写账本，但当前时点查询可能从 OpenD 读取报价。

`action=list` 支持结构化 `query`；非空白的 `query.account` 优先于顶层 `account`，省略、null 或空白时回退到顶层账户。质量门禁与账本查询使用同一个有效账户，并保留配置账户范围校验。此优先级适用于内部应用适配器直接调用；内置 Bot 仍拒绝顶层、嵌套或可信固定账户之间的冲突。

`option_positions_read action=events` 读取 canonical SQLite `trade_events`，不会读取报价：

- `limit` 默认 10，范围为 1–20；`position_effect` 当前只接受 `close`。
- 结果按 `trade_time_ms DESC, event_id DESC` 排序。`has_more=true` 时，将原样返回的
  `next_cursor` 用于下一次调用；后续页可改变 `limit`，不需要重复筛选条件。
- cursor 固定首次查询的 market、账户权限、筛选条件和事件成员边界。首次查询后写入的事件，
  即使业务时间更早，也不会进入该 cursor 流。
- `symbol` 先按标的身份规范化；例如 HK 查询中的 `700.HK` 会匹配账本里的 `0700.HK`。
  无法识别或不属于所选市场的代码会报输入错误，不会返回看似完整的空页。
- `include_total=true` 才计算冻结成员集合的 `total_count`。cursor 有效期为 30 分钟；过期、
  签名错误、权限或筛选条件变化都会明确失败，不会自动从头查询。
- cursor 签名子密钥由运行服务从既有 `inbound.operation_hmac_key` 做固定域派生，不需要
  单独配置游标密钥；缺少 inbound 密钥时返回 `DEPENDENCY_MISSING`。轮换该主密钥会使
  尚未过期的 cursor 失效。
- `snapshot_exhausted=true` 表示当前冻结集合已读完。过期后重新查询会建立新集合，因此可能
  与旧查询已经返回的记录重叠。
- 首次查询即 `snapshot_exhausted=true` 时，返回结果覆盖当前完整查询，Bot 会明确说明
  已全部返回且没有更多记录；`has_more=true` 时则明确说明仍有下一页。继续页即使读到末尾，
  单页证据仍只覆盖该页，不能单独声称覆盖完整查询。
- 请求超过单页 20 条时不得静默截断；应说明单页上限并使用分页。cursor 过期后不得自动续读，
  应说明查询快照已过期并要求重新发起查询。

继续读取示例：

```bash
./om option-positions events --config-key us --cursor <next_cursor> --limit 5 --paged --json
```

### Option Performance

```bash
./om option-performance report --config-key us --account lx --period mtd --json
```

### Close Advice

读取由计划 Tick 生成的 sealed 报告：

```bash
./om close-advice read --config-key us --option-type put --side short --json
```

`./om close-advice read` 不刷新持仓或行情，也不生成新建议。调度与主动评估均使用同一 sealed required-data 路径；显式历史路径中的非 sealed 行会投影为 `not_evaluable`。
平仓政策只支持 short put/call，并返回 `close`、`hold` 或 `not_evaluable`。Tick 报告另以 `roll_advice` 保存同轮封存行情计算的滚仓结果，平仓状态与滚仓结论独立。

统一读取最近 Tick 的持仓建议：

```bash
./om position-advice read --account sample --market US --json
./om position-advice read --account sample --market US --action roll_up --json
```

`--action` 可选 `close`、`roll_up`、`roll_down`。命令读取经过验证的最新 Daily Brief，不重新扫描或重算经济指标；过期结果保留数据新鲜度，并停止标为当前可操作。Tick 通知在“持仓”内展示每笔旧仓的首选目标、平仓 ask、开仓 bid、strike 调整、扣费净收入和净现金收益率。

主动评估（`position-advice` 已内置，需显式启用 `close_advice.enabled: true`）：

```bash
./om position-advice evaluate --config-key us --request-file /path/to/request.json
./om position-advice evaluate --config-key us --request-file /path/to/request.json --json
```

手工请求示例：`{"account":"sample","positions":[{"input_id":"manual-1","input_as_of_utc":"2026-10-30T15:00:00Z","symbol":"NVDA","option_type":"put","expiration":"2026-12-18","strike":100,"contracts_open":1,"multiplier":100,"currency":"USD","premium":2}]}`。请填写自己的持仓事实与时间；此示例不是有效行情。休市参考保留原始 DTE/价格；没有兼容封存记录时不可用。该命令显式声明行情读取与本地报告写入，属于本地物化能力，不是 pure-read；业务账本与通知无写入。

### Short Put 向下移仓

`./om position-advice roll-down` 是 Position Advice 的同级主动查询，复用内置 Position Advice 与 `close_advice.enabled` 启用边界；原 Close Advice 止盈政策仍不产生 roll 建议。

```bash
./om position-advice roll-down --config-key us --request-file /path/to/roll-request.json
./om position-advice roll-down --request-file /path/to/roll-request.json --json
```

请求文件为 JSON 对象：`{"account":"sample","lot_id":"<existing-lot-id>","max_new_expiration":"YYYY-MM-DD","min_new_strike":90,"limit":10}`。请替换账户、真实 lot 与日期；`account`、`lot_id`、`max_new_expiration` 必填，最大到期日没有默认值。`min_new_strike` 可省略，提供时必须为正数且低于旧 strike；进入移仓范围后还必须严格低于有效现价，否则为输入错误且不请求期权链。`limit` 为 1..50 的整数，默认 10，只限制排序后的展示。可在文件中选择 `config_key`；CLI 的 `--config-key us|hk` 覆盖文件值，账户/市场必须与旧 lot 相符。

查询仅替换一个旧 lot 的全部剩余张数；旧仓价内、平值或价外幅度不超过 5% 才搜索。新仓同标的、同张数、较低 strike 且严格价外，到期日不早于旧到期日且不超过请求上限，两腿扣费净增现金必须大于零。人工展示并列显示 strike 降幅、延期、新仓价外幅度、净增现金年化、新仓到期归零最高年化及相对旧仓变化（pp），并保留两腿费用、资金分母、DTE、来源/时点及缺口原因。净增现金是现金流，不等于交易盈利；旧 ask 买回与新 bid 卖出是单腿现金估算，不保证组合执行。

JSON 业务输出为 `short_put_roll.output.v1`，含旧仓快照、评估时间、请求范围 `scope`、覆盖 `coverage`、已排序 `candidates`、展示/省略数、原因及独立报告路径。`status` 表示执行/插件状态，`outcome` 区分：`not_applicable` 为旧仓价外超过 5%、`coverage=null` 且未搜索；`none` 为覆盖完整的合法零候选；`unable` 为数据缺失/过期或未评价范围使结论不足；`found` 为已找到候选，仍可能 `status=partial`。部分排名仅覆盖已评价集合，不能据此排除缺口中的机会。`disabled` 表示插件未启用；`unavailable` 为查询不可用，插件缺失与行情依赖失败通过原因码区分。新腿已确认不合格且证据完整时计入排除；真实缺失或陈旧证据仍保留覆盖缺口。查询按需读取行情并写独立请求报告；报告写入失败以 `REPORT_WRITE_FAILED` 返回执行错误，CLI 退出 2，不提供未保存成功的报告路径。主动查询不下单、不改账本、不发通知；Tick 使用同一政策消费本轮封存行情，另将结果写入 Daily Brief 持仓。完整经济口径见[移仓合同](CLOSE_ADVICE_CONTRACT.md#short-put-向下移仓主动查询)。

### Covered Call 上滚

`./om position-advice roll-up` 与 Short Put 滚仓共用内置 Position Advice 与 `close_advice.enabled` 启用边界：

```bash
./om position-advice roll-up --config-key us --request-file /path/to/cc-roll-request.json
./om position-advice roll-up --request-file /path/to/cc-roll-request.json --json
```

JSON 请求必填 `account`、已有 short call 的 `lot_id`、`max_new_expiration`（YYYY-MM-DD，不早于旧到期日，无默认值）；可选 `max_new_strike > old_strike`、整数 `limit`（1..50，默认 10，仅限制展示）。旧仓价内/平值/价外不超过 5%，先以合格账户股票快照核实全部未关闭 Call 的覆盖；新合约须更高 strike，到期不早于旧仓，允许同到期日，可仍价内。

业务对象为 `covered_call_roll.output.v1`，保留与 Put 相同的 `status/outcome/coverage` 语义；`stock_coverage` 独立记录持股依据。确认无股或覆盖不足返回 `success/not_applicable`、`coverage=null`；缺失/陈旧持股证据为 `unable`。仅推荐 `credit_roll`；两腿扣费净收入须严格大于零，零和负值均排除，原因 `non_positive_net_credit`。输出分别展示扣费净现金、每股与总行权价提升、条件性交股净改善。资金分母为 `spot×覆盖股数`，与 CSP 一样按净现金年化优先、strike 调整比例次优排序；这是两边最终均交股的条件比较，不是已实现利润或预期收益。交股是 wheel 第二步，接受原仓交股仍是有效选择，上滚不保证消除提前指派。只查询并保存独立报告，不下单、不写业务账本、不通知；详情见 [CC 滚仓契约](CLOSE_ADVICE_CONTRACT.md#covered-call-上滚主动查询)。

### Daily Brief

```bash
./om daily-brief latest --account lx --market US --json
```

该命令读取最近一次可靠成功快照，不扫描、不发送、不确认 delivery。

### Symbol 写入

只读 list：

```bash
./om symbols list --market us --json
```

编辑请求先运行 `./om symbols add --schema` 查看参数与乐观锁要求，再按根目录 [`SKILL.md`](../SKILL.md) 执行“预演 → 展示影响并获用户确认 → 带 `--apply --expected-source-sha256` 提交 → 同配置 `symbols list` / `symbols show` 回读”。

## JSON 输出契约

在任意原生命令上追加 `--json`：

```bash
./om <resource> [action] [flags] --json
```

成功或失败都返回单一 JSON 对象，常见字段包括：

```json
{
  "schema_version": "1.0",
  "tool_name": "runtime_status",
  "ok": true,
  "data": {},
  "warnings": [],
  "error": null,
  "meta": {}
}
```

集成方应：

1. 先判断退出码与 `ok`；
2. 保留 `warnings`、freshness 和 evidence；
3. 读取 `error.code` / `error.details`，不要解析 traceback 文本；
4. 不把 missing / partial / stale 转成零或成功；
5. 不根据自然语言 description 猜参数，按需调用 `--schema`。

完整集成约定见根目录 [`SKILL.md`](../SKILL.md) 与 [Agent Integration](https://github.com/liuxie066/options-monitor/blob/main/docs/AGENT_INTEGRATION.md)。

## 权限与副作用

所有写命令的副作用元数据均由 `./om <resource> [action] --schema` 客观声明，二次确认由外部 Agent 承担：

1. 产品或配置写入：例如 `symbols add|edit|rm`、`accounts add|edit|remove`、`version update`，默认预演，实际落盘需携带对应的乐观锁或确认参数（如 `--apply --expected-source-sha256`）。
2. 本地物化：例如 `scan`、`position-advice evaluate|roll-down|roll-up`，可能写本地报告或缓存，但不修改业务配置或账本。

自动化调用前应检查 `--schema` 中的 `side_effects`，并为允许的输出目录设置明确 `--runtime-root`。未知命令或已退役的 `./om tools` 会返回结构化错误，不要 fallback 到任意 shell 或内部 Python 模块。

## 与 Bot / Control 的关系

原生 CLI 与内置消息入口是不同能力面：

- 原生 `./om` CLI（配合 `SKILL.md`）：面向人工与外部 Agent；
- 确定性 Control：飞书与微信的确定性斜杠命令（`/positions`、`/status`、`/attribute`、`/confirm` 等）、pending operation、人工确认和审计；
- 可选 Linux Mode B `/prompt` 与周报后置 AI 分析（`src/application/analysis/`，见 [Phase 1b 生产基线](OM_PHASE1B_PRODUCTION_BASELINE.md)）；旧进程内 `om_chat` 对话循环及 `om bot run` / `eval` 已退役；
- R2.3 目标演进规划彻底退役内部 Bot 定位并解除原生 CLI 对 `agent_tools` / `tool_execution` 的内部依赖，详见 [ARCHITECTURE.md](ARCHITECTURE.md#3-外部入口原生-cli入站通道与-bot-遗留演进)。

详细边界见：

- [OM Capability Surfaces](OM_AGENT_CAPABILITY_MAP.md)
- [Inbound Control](INBOUND_CONTROL.md)
- [Bot Design（历史档案与现行重放/出站权限边界）](BOT_DESIGN.md)

### `trade_attribution_read`

只读当前配置账户的成交策略归属、候选身份、原因和数量覆盖。输入 `account`（必填），可选
`execution_key`、`symbol`、`status`、`cursor`、`limit`（1–100）及配置选择。响应返回 `market`、`rows`、
`next_cursor` 和证据完整性。`symbol` 使用规范化标的身份；无法识别或与所选市场不符会报输入错误。
`next_cursor` 是不透明的续页值，绑定首次查询的账户、市场和筛选条件；续页可省略筛选条件，
但显式改动会报错。游标有效期为 30 分钟；旧版仅含事件 ID 的游标须重新查询。
账户、物理 broker 身份与配置不一致时不能确认；查询不更新 Inbox 或 Control operation。
已确认组合在正常单腿全平或部分平仓后，沿用仍有效的原归属，包括经现有精确证明校验的旧式受控确认。原确认覆盖的同一推荐证据不会仅因开放两腿不完整而成为新的归属竞争；新成交成员及其他推荐证据仍参与正常仲裁，新成交投影缺失或数量不一致也不会被当作已证明不存在竞争。
原确认、精确成员身份和当前数量均通过校验时，相关 `rows` 还返回 `combo_members`：每个成员包含 `lot_id`、`open_event_id`、`leg_role`、`contract_key`、`position_side`、原开仓数量 `contracts` 和当前剩余数量 `contracts_open`，包含已无剩余数量的原成员。
该字段缺省表示未提供已核验的原组合成员证据，不表示成员数量为零；零剩余数量本身也不说明具体终结原因。读取不重写原确认、不重新归组，也不补发历史配对回执。
`prepare_confirmation=true` 会观察当前持仓容量并生成确认所需的 `input_hash`；其中纯股数校验的 Covered Call 归属 `input_hash` 仅绑定账户权威与持仓快照，不绑定现金或瞬时汇率浮点；Sell Put 归属在保留 FX 有效性与现金容量风控门禁的前提下复用新鲜缓存且不因瞬时汇率微幅抖动阻断确认。
Wheel Call 候选同时附带基于账本剩余成本与退出费用计算的成本底线证据（`meets_cost_floor`、`cost_per_share`）及同交易日内成交前最近有效 Wheel 扫描推荐命中信息（`scan_recommendation_matched`、`scan_recommendation`），按命中推荐与成本底线优先确定性排序，且保留全部低于成本底线的分支供人工选择。
已标为 `proposal_expired` 的组合可在此预览中重新匹配当前完整开放两腿和历史已送达候选；
只有唯一的精确匹配可供人工确认。默认本地读取仍阻断过期提案，并显示 `combo_proposal_expired`。
预览不更新提案；确认事务重新核对当前证据和哈希，同时写入两腿及组合身份。旧预览须重新生成，
重复确认沿用既有幂等回读。不会延长旧提案期限或自动重新激活。
人工操作见 [Inbound Control](INBOUND_CONTROL.md#已入账成交的策略归属)。

归属规则只有一套当前写入路径（v2 生效记录已按账户与市场收敛；已启用 v2 的来源按成交时间自动归属，
历史未归属或冲突记录须在证据完整时人工确认，不把缺失证据或账户总额变化当作归属证明）。

## 出金人工订正

`./om withdrawals correct` 默认预演，按 PM 记录选择平账、恢复预扣或取消；提交需预览指纹和幂等操作 ID（`--apply --confirm --expected-hash <hash> --operation-id <id>`，见 `./om withdrawals correct --schema`）。参数与状态处理见 [出金预扣与手动订正](WITHDRAWAL_RESERVES.md)。
