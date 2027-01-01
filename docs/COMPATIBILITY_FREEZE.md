# 兼容面冻结反馈

- **状态**：当前约束
- **更新时间**：2026-10-30

本文冻结仍在使用、但不再承接新功能的兼容入口。冻结不是立即删除：bug、数据正确性、安全、
幂等和 readback 可以修；新字段、新命令、新策略和新 schema 必须进入 canonical owner。只有退出
证据完整时，才能在独立改动中删除冻结面。

## 反馈结论

这套“只修不增”边界仅适用于下表仍在使用的兼容面。

## 冻结矩阵

| 冻结面 | 允许 | 新功能 owner | 退出证据 |
|---|---|---|---|
| `notify_symbols.py`、legacy renderer、`alert_engine.py` 用户正文投影 | 修手工兼容入口的渲染崩溃、错字、漏字段和 alert 误报；不增加新正文能力 | scheduled 与 preview 用户正文进入 Daily Brief service / repository / renderer | 普通 tick 已不再写 `symbols_notification.txt` / `symbols_alerts.txt`；待 `--stage-only alert|notify` 和 direct module caller 清零后删除 legacy 实现 |
| lifecycle / position projection / current decision / cash conversion / order fee migration 与 `ledger.api` migration re-export | 修 inventory、verify、apply、幂等、replay、readback 和旧事实对账 | 日常能力进入 `ledger.commands`、`ledger.queries`、projection；cash / fee 新语义在写入时形成 canonical provenance | 生产 inventory / pending 为零，CLI 已直连 migration owner，`ledger.api` 不再有 caller 后移除 re-export |
| ignored OI / volume flags、`OM_SECRET_BACKEND=env`、旧 credential env、`--config-path` alias、service credential migration | 保持旧调用可解析；修显式兼容路径 | 策略参数进入 Candidate Engine + YAML；secret 进入 Keychain / systemd credentials；参数使用现行 canonical 名称 | 运行诊断、CI、生产 unit、文档和 caller 均不再使用后删除；不得借兼容入口增加新 secret 或参数 |
| `python -m src.application.*` 旧入口、option-position repository wrapper、Futu combined client | 修现有参数解析或旧 backend 崩溃；wrapper 只转调 | 人工与结构化入口统一使用 `./om`（`--schema` / `--json`）；能力进入现有 application facade 或 capability client | caller 和测试完成迁移后删除 wrapper / `__main__`；已退休 candidate CSV 参数只保持拒绝，不得复活写出 |
| `compatibility_amount`、旧 fees / fee、旧 market 列、非 Futu `fetch_source` 名字 | 只读旧事实并保持审计可解释；冲突继续 fail closed | 新费用进入 fee provenance，新持仓字段进入当前 portfolio schema；实际行情读取保持 Futu / OpenD owner | 历史事实和兼容 reader 无引用后，按独立数据迁移与 readback 证据删除 |

手工告警入口 `run_alert_engine` 和 `python -m src.application.alert_engine` 的当前摘要是必需输入：
文件缺失或没有可解析列（零字节、纯空白）时失败，不生成提醒/变化报告，也不更新前次快照。
含列头、零数据行的 CSV 仍是合法空结果；前次快照允许缺失或无列内容，表示尚无比较基线。

历史说明（Combo Yield 开仓与 `combo_yield_rank_key` 已退役，见 `docs/public_surface_retirements.json` 与 [STRATEGY_ARCHITECTURE.md](STRATEGY_ARCHITECTURE.md#combo-yield已退役)）：手工兼容告警与历史快照读取不再生成新的 Combo Yield 候选，仅保留历史只读与在途结案兼容。

手工 compact CC 正文用同一已解析整数可卖数量生成标记及数量行：明确可卖 0 张时显示黄色标记，
并保留上游以“当前”或“所需”开头的限制备注；其余 CC 沿用原有标记及省略备注的简约布局。
该约束属于手工兼容正文，不改变 Daily Brief。

## 不冻结的 canonical owner

以下生产核继续演进，但不得再建平行实现：

- Candidate Engine、Cash-Secured Put (CSP) / Covered Call (CC) / Wheel steps（原 Combo Yield 开仓 steps 已退役）；
- Daily Brief service、repository、renderer；
- ledger commands、queries、projection；
- trade intake / lifecycle（migration 与 backfill 除外）；
- required-data 与 tick spine；
- `./om research collect ...` 与 `./om research archive ...`。

`preview_notification` 已退出 frozen legacy renderer：它现在只投影持久化 Daily Brief，
并与 `daily_decision_brief_read` 共用 selector、查询与 renderer owner。

account 子进程配置权威只绑定
`output_runs/<run_id>/accounts/<account>/state/config.override.json`、其 SHA-256 与父进程保留的 canonical bytes。
历史 run account 目录下的同名 sibling 文件仅保留原始证据，不读取、不回退，也不得恢复为第二条配置通道。

## 变更检查

改动触及上表左列时，必须先回答：

1. 这是修复现有行为，还是新增行为？
2. 新增行为的 canonical owner 是谁？
3. 若要删除，退出证据是否同时覆盖 caller、公开合同、数据和 owning tests？

冻结面上的新增行为应停止并移到 canonical owner。冻结面上的回归修复应在变更说明中写明
“只修不增”。Architecture guard 只为可静态断言的高价值边界增加；不把整张表复制成脆弱的源码文本测试。


## 无调用者代码退役（2026-09-15）

已移除旧 short-vol 评分分支、旧配置初始化模块、两个调度包装函数、四个 Bitable 写入/字段接口，以及 SciPy 直接依赖。

- short-vol 保留 `ShortVolPortfolioContext`、`portfolio_concentration_fields` 及其辅助函数；集中度算法与缺失数据语义不变。
- smoke 配置初始化使用现行 YAML authoring/build 和账户 mutation owner。
- 调度只移除 `scheduled_scan_targets_for_date` 和 `resolve_markets_to_run`；底层调度 owner 保留。
- Bitable 保留 records 读取、pagination、鉴权、HTTP、缓存和消息能力。
- `provider_chat_completion_payload_options` 无消费者，已移除。两个 Python HTTP 请求实现由 `src/application/bot/runtime.py` 使用，必须保留；URL resolver 仍供诊断使用。

删除资格以当前消费者为准。原审计基线中 Python HTTP 实现无调用者，但合并前最新 main 已引入 Bot Python runtime，因此本次不删除这些实现。普通 scheduled 正文仍由 Daily Brief 负责，Tick 兼容正文链的退役不属于本批。

## 回测指标退役（2026-10-30）

用户要求不再保留旧兼容实现。当前源码移除 summarize/compare 的 v1/v2 公开接口及专用辅助代码，不提供转发或 OM → OB 依赖。调用方使用 OptionBench 的 csp_metrics 模块；公式测试随 owner 归 OB，OM 保留估值、市场/FX 资格、费用及规范现金基础测试。退役记录见 `docs/public_surface_retirements.json`。历史固定 wheel、锁和报告保持原件，不作为当前源码的兼容实现。

## OptionBench 采集与打包解耦退役（2026-12-03）

经用户批准，OM 与 OptionBench 完成全面解耦：移除生产热路径 `research_prescreen` 写入、9 个纯 OB 研究采集模块及 15 个 CLI 子命令、`om_strategy_core` wheel 打包壳、`strategy_sample_verify` 离线核对模块、以及 `domain/domain/performance/strategy_evaluation.py` 中的离线组合估值模拟器与 `cash_conversion.py` 的 2 个纯 OB FX 投影函数。`domain/domain/strategy_core.py`（含 `runtime_identity()`）、休市正股收盘估值与原生日历资格（`eligible_stock_marks`、`completed_daily_close_market`、`completed_stock_close_reference`、`trading_calendar_dates`、`intraday_trading_age_from_calendar`）、以及 OM 自身运维研究工具（`collect`/`handoff`、`storage_baseline`/`storage_gc`、`historical_cleanup`、`archive_*`）全部保留。退役记录见 `docs/public_surface_retirements.json`。

## 外部 CLI Tool Gateway（`./om tools` / `./om-agent`）退役（OM #1551 阶段 3）

经用户批准，外部 CLI Tool Gateway 对外正式退役：

- 物理移除根目录 `om-agent`、旧网关包 `src.interfaces.agent`（含 `__init__` 与 `cli`）、旧安装脚本 `install_agent_plugin.sh` 与发布附件 `om-agent-spec.json`，并在 `docs/public_surface_retirements.json` 完成公开面退役登记。
- 外部 Agent、人工与脚本统一通过原生 `./om` CLI（离线 `./om --version` / `./om --schema` / `./om <cmd> --schema` / `--json`）及仓库根目录 `SKILL.md` 交互；发布附件切换为 `om-schema.json`。
- 调用已退役的 `./om tools ...` 在运行环境发现之前离线返回退出码 `2`：`--schema` 统一走 `handle_schema_request` 返回单一 `UNKNOWN_COMMAND` JSON；普通 `tools` 命令在 `--json` / `--format json` 下返回单一 `COMMAND_RETIRED` JSON，非 JSON 模式写 stderr。
- 飞书/微信确定性斜杠命令（`src/application/bot/control/`）与可选 Linux Mode B `/prompt`（`src/application/analysis/`）保留；`agent_tool_registry` / `execute_tool` / `agent_tools/`（含 `project_context`、`project_files`）不再对外作为 CLI Tool Gateway 暴露，目前作为内部模块仍由确定性 Control 与部分原生 CLI 处理器复用，目标解耦与退役路线见 [ARCHITECTURE.md](ARCHITECTURE.md#3-外部入口原生-cli入站通道与-bot-遗留演进)。
- 跨版本升级迁移边界：已发布的旧控制器内部仍依赖 `om-agent` / `om-agent-spec.json`，无法直接由旧实例原地跨入阶段 3+；首次跨界须按 `docs/RELEASE_PROCESS.md` 约定由独立目录中的新控制器执行 `./om update apply`，受管实例确认无需回滚后再由操作者手动清理 `~/.local/bin/om-agent`。
