# Tool Gateway Getting Started

这份文档只服务一种场景：

> 你要把 `options-monitor` 当作本地 Tool Gateway 工具来接入和调用。

如果你只是普通使用者，请先看 [GETTING_STARTED.md](GETTING_STARTED.md)。

---

## 1. 安装 agent 插件

```bash
bash scripts/install_agent_plugin.sh
```

如果本地还没有 Python 环境：

```bash
python3.12 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt -c constraints.txt
```

`requirements.txt` 已包含 `futu-api`，用于补齐本地 `futu` Python SDK。

---

## 2. 查看 Tool Gateway 工具清单

```bash
./om tools spec
```

这会输出工具 manifest（JSON）。`om-agent` 的全部公开命令和参数继续兼容；新调用推荐 `om tools`。环境、权限及输出规则见 [Tool Reference](TOOL_REFERENCE.md#参数环境与输出兼容)。

---

## 3. 初始化运行配置

普通本地初始化走 `./om setup check` 和 YAML starter：

```bash
./om setup check
./om config init --account-label YOUR_ACCOUNT_LABEL --market us --us-symbol YOUR_US_SYMBOL --symbol-strategy YOUR_US_SYMBOL=csp --csp-max-strike YOUR_US_SYMBOL=YOUR_MAX_STRIKE --output config.yaml --runtime-output-dir . --futu-acc-id YOUR_FUTU_ACCOUNT_ID
```

首次初始化通常会生成：

- `config.yaml`
- 所选市场的快照（上例为 `config.us.json`）
- `config.bot.json`

默认最小配置下：

- `option_positions` 只需要本地 SQLite
- Feishu 只在你使用独立 Holdings 上下文导出命令、Feishu 出站通知或 inbound Bot 时才需要配置相应凭据；开仓扫描的账户风险不读取该表

---

## 4. 跑一个最基本的检查

```bash
./om doctor --config-key us
./om tools run --tool healthcheck --input-json '{"config_key":"us"}'
```

如果你想先确认“配置本身是否合法”，优先跑：

```bash
./om tools run --tool config_validate --input-json '{"config_key":"us"}'
```

如果你配置了本地 env-file，先跑 settings 诊断确认普通设置和写入开关，再用只显示状态的 secrets 诊断确认凭据：

```bash
./om settings doctor
./om secrets status
```

配置优先级和工具边界的完整解释，以根目录 `CONFIGURATION_GUIDE.md` 为准。

healthcheck 会额外给出本地 `ledger_store` 和 `option_positions_bootstrap` 状态：

- `ledger_store` 用来确认当前读写的 SQLite 路径和 `trade_events` / `position_lots` 行数
- `option_positions_bootstrap` 只反映本地接管/legacy 迁移状态；Feishu `option_positions` 不再作为 bootstrap 输入

如果要显式指定配置路径：

```bash
./om tools run --tool healthcheck --input-json '{"config_path":"config.us.json"}'
```

---

## 5. 跑一个只读工具

```bash
./om status --config-key us
./om runs --limit 10
./om logs --run-id <run-id> --lines 50
./om tools run --tool runtime_runs --input-json '{"limit":10}'
./om tools run --tool runtime_logs --input-json '{"run_id":"<run-id>","kind":"tool","lines":50}'
./om tools run --tool manage_symbols --input-json '{"config_key":"us","action":"list"}'
```

---

## 6. 收集与归档 Research 证据

如果目标是让 MacBook 上的 Codex 分析线上版本质量、持仓/交易一致性，或多账户策略影响，使用独立的 Research 侧线：

```bash
./om research collect --config-key us --scope full --output both --no-write-outputs
./om research archive inventory --remote prod
./om research archive pull --remote prod --ssh-target <host>
./om research archive verify --remote prod
```

Research 不属于 `./om tools` manifest，也不能修改 runtime config、交易状态或通知，但它不是统一的“零写入”命令组：`collect --no-write-outputs`、archive inventory 和 archive verify 是只读；archive pull 只有显式 `--write` 才拉取并写入本地归档。执行前应查看具体子命令的 `--help` 和输出参数。线上调度系统的状态需要通过 `scheduler_evidence` 或 `--scheduler-evidence-json` 传入。

`archive verify` 只报告当前本地结构，不刷新或覆盖 `pull --write` 保存的来源校验证据。远端清理仍需匹配该来源证据，并重新检查当前两端内容；缺少证据时，应针对预期 SSH 来源重新执行 `archive pull --write`。

---

## 7. 常见环境变量

- `OM_OUTPUT_DIR`：覆盖 Tool Gateway 工具输出目录
- `OM_RUNTIME_ROOT`：覆盖运行时状态根目录；`option_positions` SQLite 位于 `<runtime_root>/output_shared/state/option_positions.sqlite3`
- `OM_AGENT_ENABLE_WRITE_TOOLS=true`：允许部分写操作工具

---

## 8. 下一步看哪里

- 维护入口导航：[`AGENT_WIKI.md`](AGENT_WIKI.md)
- 当前架构边界：[`ARCHITECTURE.md`](ARCHITECTURE.md)
- Inbound 控制面：[`INBOUND_CONTROL.md`](INBOUND_CONTROL.md)
- Tool Gateway JSON 合同：[`AGENT_INTEGRATION.md`](AGENT_INTEGRATION.md)
- 工具说明：[`TOOL_REFERENCE.md`](TOOL_REFERENCE.md)
- Linux / Mac 服务化部署：[`DEPLOY_LINUX_MAC.md`](DEPLOY_LINUX_MAC.md)
- 配置字段说明：[`../CONFIGURATION_GUIDE.md`](../CONFIGURATION_GUIDE.md)
