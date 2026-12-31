# Install

这份文档只回答一个问题：怎么把 `options-monitor` 安装到机器上。

安装不会创建 runtime config，不会写 env secrets，不会启动 systemd/launchd，也不会连接 OpenD、Feishu 或修改 SQLite 状态。默认会创建用户级 `om` wrapper，方便从任意目录启动（旧 `om-agent` 入口已退役）。

OM 使用 **Python 3.12 或更高版本**。默认安装器通过 `uv` + 锁定 Python 3.12 消费通用 Release 源码归档（全部官方能力均已内置，不再发布外置插件 wheel），不要求用户预装系统 Python、Git 或 Homebrew；显式 `--source` 安装另有前置条件。富途 OpenD 是独立程序，仍需用户按官方说明安装、登录。

## 默认安装（uv）与源码安装

默认安装（不加 `--source`）使用 `uv` + 锁定 Python 3.12 消费 `ubuntu-latest` 产出的通用核心 Release 资产（`options-monitor-<tag>.tar.gz`、`VERSION`、`om-schema.json`；全部官方能力均已内置于源码归档，不再发布独立插件 wheel），由以下三个平台共用：

| 平台 | 默认安装路径（`uv` + 通用核心资产） | 源码 / 受控服务路径 |
|---|---|---|
| `macos-arm64` | 支持（共用通用核心 Release 资产） | 支持 `install.sh --source` |
| `macos-x86_64` | 支持（共用通用核心 Release 资产） | 支持 `install.sh --source` |
| `linux-x86_64` | 支持（共用通用核心 Release 资产） | 支持 `install.sh --source` 及 systemd 受控升级 `om update apply` |

原平台预构建 `runtime-bundle` 大包构建与锁文件体系已退役（历史已发布的 `v4.6.9` `macos-arm64` 资产仍保留于历史 Release，但后续版本不再构建或附带平台大包）。最低系统/运行环境自检不证明券商连接、服务运行或通知投递可用。

默认安装流程：
1. 安装端仅需基础 shell、`tar`、`awk`、`sed`、`sha256sum` 或 `shasum`，联网安装还需 `curl`。
2. 优先复用本机已安装的 `uv`（按 `--uv` / `UV_BIN`、`PATH`、`$PREFIX/tools/uv/uv`、`$HOME/.local/bin/uv`、`$HOME/.cargo/bin/uv` 顺序查找）；若未安装且允许联网自举，则按固定版本 `0.14.0` 与内置平台 SHA-256 校验下载官方 `uv` 归档，私密安装到 `$PREFIX/tools/uv/uv`，不修改 `~/.bashrc` / `~/.zshrc` 等 shell 配置。若禁止自动下载（`--no-bootstrap-uv` / `--offline` / `--asset-dir`）或校验失败，会明确报错并给出手动安装指引，不会静默回退源码安装。
3. 通过 GitHub Release API 校验目标稳定 Release 的 `tag_name`、`draft=false`、`prerelease=false` 与 `options-monitor-<tag>.tar.gz` 的上传状态、大小和 SHA-256 摘要，校验通过后再以安全 `tarfile` 检查（拒绝越界路径、重复项与链接/特殊文件）解包。
4. 通过 `uv --no-config venv --no-project --relocatable --seed --python 3.12`（离线模式省略 `--seed` 并加 `--no-python-downloads`）创建可搬迁虚拟环境，用 `uv pip install` 安装 `requirements.txt`（受 `constraints.txt` 约束；可选 `--with-server` 安装 `requirements/server.txt`，并按有效启用配置或显式 `--with-feishu` / `--with-broker-longbridge` 按需安装对应可选 SDK），写入只读安装来源清单 `om.install.json`，并验证全部内置能力就绪且无已退役外置分发残留。

本地/离线资产安装（`--asset-dir` / `--offline`）：
- 将目标版本的 `options-monitor-<tag>.tar.gz`（以及可选的 `options-monitor-<tag>.tar.gz.sha256` 与预构建依赖目录 `wheels/`）放入本地目录后，可执行：
  ```bash
  bash /tmp/options-monitor-install.sh \
    --version "<release-tag>" \
    --asset-dir "/path/to/release-assets" \
    --sha256 "<64-hex-sha256>"
  ```
- 完全无公网环境可追加 `--offline`（隐含 `--no-bootstrap-uv`，要求显式 `--version`、本地已装 `uv` 或 `--uv PATH`、本机可用 Python 3.12、可验证的归档 SHA-256，以及预构建 `wheels/` 目录）。由于 `futu-api` 在 PyPI 以 sdist 分发，准备离线 `wheels/` 时请使用 `pip wheel -r requirements.txt -c constraints.txt -w wheels/` 预先编译生成完整 `.whl` 集合（若启用飞书长连接或长桥，另将 `requirements/feishu.txt -c constraints/server.txt` 或 `requirements/longbridge.txt` 的 wheel 放入同一 `wheels/` 目录）；全部官方能力均已内置，无需额外构建或下载任何插件 wheel。

新 Release 发布后，正文状态区段在全部通用核心资产（`options-monitor-<tag>.tar.gz`、`VERSION`、`om-schema.json`）完成远端回读前可能短暂显示 `building`，全部核心资产的大小与 SHA-256 回读一致后标为 `ready`；若发布、回读或状态收尾失败，正文会标为 `failed`，请查看 Actions 日志并等待维护者重试。发布校验规则见[发布流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#自动发布)。

默认安装解析最新稳定 Release，缺少目标版本资产、摘要不符、目标为 pre-v3 历史版本或平台不受支持时会明确失败，不会自动改用旧版本或回退源码（安装历史 pre-v3 版本请使用对应版本 tag 自带的 `scripts/install.sh`，回滚已部署实例请使用 `om update rollback --to-version <version>`）。已有同 tag 有效本地安装的重复执行走只读核验快路径：若当前活动 `.venv` 已满足本轮有效配置与显式参数要求的 SDK 且无残留旧分发则幂等通过；若缺少所需可选 SDK 则明确拒绝并给出安装或升级指引，绝不原地改写活动 `.venv`。

如果部署受管长期运行服务（使用 `om update apply` 自动升级，如阿里云 Linux systemd 生产环境）或需要开发依赖（`--with-dev`），请准备 **Git、Python 3.12+ 和 venv 支持** 并显式指定 `--source`：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh -o /tmp/options-monitor-install.sh
bash /tmp/options-monitor-install.sh --source
```

这仍只安装已发布版本，不包含 `main` 上尚未发布的改动。固定版本追加 `--version <release-tag>`；开发 checkout 见 [Manual Install](#manual-install)。Homebrew 只是准备源码依赖或手动安装 `uv` 的可选途径，默认安装不需要它。

## Quick Install

在 macOS（Apple Silicon / Intel）或 Linux x86_64 上，默认解析并安装最新稳定 GitHub Release（不安装浮动 `main`）：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash

"$HOME/.local/bin/om"
```

安装器始终安装已发布版本，不安装 `main` 上尚未发布的改动；新 CLI 参数以所安装版本的 `om setup init --help` 为准。

通用源码归档由仓库 `.gitattributes` 的 `export-ignore` 生成，排除开发指令 `AGENTS.md`、`CLAUDE.md` 和 `.agents/`（含嵌套目录），避免安装产品时将维护者的私人称呼和开发约定加载到用户 Agent；默认 `uv` 安装与显式 `--source` 安装在解包/clone 后均执行相同防御性排除，也覆盖旧 tag。仅 `--source` 安装保留 Git 元数据供 Git 升级缓存使用；默认 `uv` 安装写入 `om.install.json` 供 `om version check` 无 Git 检查新版本。重复安装的已安装快路径不清理已有文件，开发者直接 clone 的工作区也不受影响。

源码新发布路径在创建 venv、安装依赖和加载该版本 Python 模块前，核对请求 tag 的提交与检出 HEAD 一致，
并验证顶层 `VERSION` 与请求版本相同；tag 缺失或版本身份不符即失败，保留既有 current 和 CLI。
轻量 tag 与注解 tag 均可安装。

产品归档纳入仓库根目录 `SKILL.md`（供外部 Agent 发现原生 `./om` 用法），不包含已退役的 `om-agent`。`scripts/` 仅保留产品运行与受控升级必需脚本（`install.sh`、`python_runtime.sh`、`auto_close_schedule.sh`、`release_check.py`、`om_root_upgrade.py`）；构建、巡检与纯维护脚本不随产品归档分发。`tests/`、`release/`、`memory/`、`codex/` 和 `.devflow/` 也不纳入归档。

安装输出会明确打印解析到的 release tag，例如：

```text
[install] resolved latest release: v<version>
```

需要复现、回滚或固定生产版本时，使用可审计的两步安装并显式指定 release tag：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh -o /tmp/options-monitor-install.sh
bash /tmp/options-monitor-install.sh --version "<release-tag>" --prefix "$HOME/apps/options-monitor"
```

安装脚本默认把 wrapper 写到 `$HOME/.local/bin`。如果该目录不在 `PATH`，安装输出会提示：

```bash
export PATH="$HOME/.local/bin:$PATH"
```

如果不想创建全局命令，加 `--no-install-cli`；此时使用 fallback：

```bash
"$HOME/apps/options-monitor/current/om"
```

安装完成后只打印实际入口的 shell 引用命令：有 wrapper 时使用实际 `--bin-dir` 下的 `om`，否则使用 `current/om`，兼容中文与空格路径。它进入统一首页，不强制追加 `setup init`，也不自动启动向导或连接券商。

如果需要换 wrapper 目录，用 `--bin-dir PATH`。如果目标目录里已有未知来源的 `om`，installer 会拒绝覆盖；确认要接管时才使用 `--force-cli-wrapper`。非受管实例从旧版升级到 Stage 3+ 且开启 `--install-cli` 时，安装器会自动安全清理指向同一 `--prefix` 的旧受管 `om-agent` wrapper（绝不触碰非受管脚本或其他前缀的 wrapper）。

默认 `uv` 安装与 `--source` 均包含核心运行依赖与全部内置官方能力，关闭的可选功能不要求配置凭证，也不自动安装可选第三方 SDK；如需服务端依赖可加 `--with-server`，如需按需显式安装可选 SDK 可加 `--with-feishu` 或 `--with-broker-longbridge`（两种模式均支持；`--with-dev` 仅限 `--source`；安装器同时按有效配置自动选择所需可选 SDK，不修改配置）。例如安装含飞书长连接 SDK 的源码实例：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source --with-server --with-feishu
```

## 官方可选插件

OM 已将全部官方能力收编为单一 `PLUGIN_CATALOG`（schema 3）中的内置懒加载模块（`position-advice`、`pm`、`feishu`、`wechat`、`market-opend`、`broker-futu`、`broker-longbridge`），随 OM 源码归档一起安装与升级，不再发布独立外置 wheel 或 `om-plugins.json` / `om-plugins.md`。OM 仍严格区分 **内置能力就绪**、**可选 SDK 就绪**、**业务启用（enabled）** 与 **运行就绪（ready）**：

```bash
om plugins list                              # 离线只读查看全部内置能力与可选 SDK 就绪状态
om plugins list --format json
```

- `om plugins` 仅保留只读 `list` 子命令；`install` / `uninstall` 已随外置 wheel 体系一并退役。
- 全部内置能力在未启用时保持懒加载，冷启动不导入 `futu`、`lark_oapi` 或 `longbridge` SDK。
- 若当前 Python 环境中仍残留历史已退役的 `om-*-plugin` pip 分发，`om plugins list` 与 `om setup check` 会明确告警，升级校验与 `scripts/release_environment.py` 会拒绝放行。
- 业务启用仍由配置独立控制：`portfolio_management.enabled`、`close_advice.enabled`、`channels.feishu`、`channels.wechat_clawbot` 以及 `accounts` / `markets` 配置；安装或升级绝不代为修改启用状态（仅从更早外置 `position-advice` 版本首次迁入内置版时按 L006 规则保留原业务意图）。

## 可选 PM 与长桥依赖

PM（`pm`）与富途券商（`broker-futu`）、OpenD 行情（`market-opend`）均已随 OM 内置，无需单独安装任何插件包。PM 默认关闭，仅保留出金预留/核对现金流与非富途估值两类读取，不发送或补发成交刷新请求。在配置中设置全局 `portfolio_management.enabled: true` 才启用；未启用时 OM 不加载 PM 客户端，也不连接 PM 服务。详情见[配置契约](../CONFIGS.md#可选能力与长桥账户)。

长桥资产适配使用独立可选 SDK 依赖（固定 `longbridge==5.3.0`），默认运行依赖不安装它：

```bash
./.venv/bin/python -m pip install -r requirements/longbridge.txt
```

安装器（默认 `uv` 与 `--source`）及受控升级（`om update apply`）均会按有效配置自动检测是否存在活跃 `longbridge` 账户（或显式传入 `--with-broker-longbridge`），仅在启用时安装 `requirements/longbridge.txt`，关闭时不装；运行时若配置启用长桥但缺少或版本不匹配 `longbridge==5.3.0`，会明确报错并指明 `requirements/longbridge.txt`。长桥 SDK 不在冷启动或 provider 选择时自动载入；SDK 安装不完成账号凭据绑定，也不证明连接和数据权限可用。

开发与 CI 的 `requirements/dev.txt` 保持精简（含 `requirements/runtime.txt` 与 `requirements/feishu.txt`，配合 `constraints/dev.txt`），不再包含本地插件目录安装项。受控升级按有效配置决定是否安装 `requirements/feishu.txt` 与 `requirements/longbridge.txt`，共享 venv 缓存盐已升至 `v3`，不会复用旧外置包环境；从旧版本首次跨界迁移及历史回滚规则见[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

## 内置持仓建议（Position Advice）

`position-advice` 随 OM 内置安装与升级，代码位于 `domain/domain/position_advice/`，与其余六项内置能力统一在 `PLUGIN_CATALOG`（schema 3）注册，通过 `om plugins list` 只读展示。

**内置不等于业务启用**：新配置中 `close_advice.enabled` 默认为 `false`，需在 `config.yaml` 或 `om close-advice configure` 中显式开启后才会执行止盈与移仓评估及通知；核心持仓风险监测由运行层独立开关 `core_risk_enabled`（默认 `true`）控制，与 `close_advice.enabled` 解耦。

从旧外置插件版本（如 v4.6.124 或更早的 v4.6.9–v4.6.122）首次跨界迁移到全内置 v3 版本时，同 `--prefix` 直接重跑 `scripts/install.sh` 会在切换 `current` 前安全拒绝（此时既有 `om` 仍指向旧版本，且 `./om` 会优先从当前工作目录解析 `src`）；须先 `cd` 到已核验的新版本目录再执行 `cd <abs-new-release-dir> && ./om update apply --repo-root <abs-current-symlink> --runtime-root <abs-runtime-root> --target-version <version>`（旧 `current` 软链与运行根均传绝对路径；默认预览不切换 `current`、不修改业务配置，核对后再加 `--confirm`；该路径要求可用的 Git/源码升级缓存前提）。无源码升级缓存的纯 `uv` 个人部署若需并行体验或切换，请使用独立 `--prefix <abs-new-prefix>` 并显式附加 `--no-install-cli`（避免覆盖共享的 `$HOME/.local/bin/om`），先 `cd <abs-new-prefix>/current` 再执行 `export OM_RUNTIME_ROOT=<abs-isolated-runtime-root> && ./om`（勿从含旧 `src/` 的工作目录直接用绝对路径调用，也勿在核对配置与可选 SDK 前复用旧运行根或 `~/.config/options-monitor/runtime-root`），详见[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

## 可选消息渠道

飞书（`feishu`）与微信（`wechat`）传输实现均已随 OM 内置（`src/application/plugins/feishu/` 与 `src/application/plugins/wechat/`），默认关闭且冷启动零 SDK 导入。Feishu Bitable 数据集成独立于消息通道。

- **微信（`wechat`）**：仅用 Python 标准库，无额外第三方 SDK 依赖。
- **飞书 REST 通知**：仅用 Python 标准库，不需要安装 `lark-oapi`。
- **飞书长连接入站（`feishu-ws`）**：仅在有效配置启用飞书长连接收信（`channels.feishu.enabled: true` 且 `channels.feishu.receive_enabled: true`，或旧形态 profile 启用 `feishu_ws`）时依赖 `lark-oapi`；关闭时不安装，缺包时明确报错并指明按需安装命令：

```bash
./.venv/bin/python -m pip install -r requirements/feishu.txt -c constraints/server.txt
```

安装器（默认 `uv` 与 `--source` 均可传 `--with-feishu`）及 `om update apply` 会按有效配置自动选装该 SDK；安装不启用任何渠道，按[配置契约](../CONFIGS.md#消息渠道)独立配置各渠道总开关、收信与主动通知。

## macOS

macOS 提供本地手动运行和 LaunchAgent 入口；Apple Silicon（`macos-arm64`）与 Intel（`macos-x86_64`）默认均通过 `uv` + 锁定 Python 3.12 消费通用核心 Release 资产。

以下前置条件仅用于显式源码安装，默认 `uv` 安装不需要这些步骤：

```bash
xcode-select --install
python3.12 --version
```

Python 需要 3.12 或更高版本。

已有 Homebrew 时可用下列方式准备源码依赖或手动安装 `uv`；也可使用其他受信来源，默认安装不强制要求 Homebrew：

```bash
brew install python@3.12 git
```

安装代码：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source

om setup check
```

如果这台 Mac 要跑 Feishu long-connection inbound：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source --with-server --with-feishu
```

本地手动运行可以继续使用 repo 内忽略文件：

```text
.env/options-monitor.env
```

完成 `om setup init` 后，推荐从 `om` 日常菜单管理配置和服务。普通设置默认位于所选运行目录的 `options-monitor.env`；通知、Bot 和秘密存储分别配置。`om service install`、`om service start` 和 `om service stop` 均先预览，确认后才执行。详见[首次运行指南](GETTING_STARTED.md#6-可选长期运行服务)。下面的 `service render` 保留给需要单独检查或导出服务文件的高级使用者。

如果要渲染 launchd 服务，推荐把 env-file 放在 Mac 的 Application Support：

```bash
mkdir -p "$HOME/Library/Application Support/options-monitor"
cp -n configs/examples/options-monitor.env.example "$HOME/Library/Application Support/options-monitor/options-monitor.env"
om settings doctor --env-file "$HOME/Library/Application Support/options-monitor/options-monitor.env"
```

macOS 服务化使用：

```bash
om service render \
  --target launchd \
  --runtime-root "$HOME/Library/Application Support/options-monitor" \
  --env-file "$HOME/Library/Application Support/options-monitor/options-monitor.env" \
  --markets us hk \
  --accounts lx sy \
  --config-yaml "$HOME/Library/Application Support/options-monitor/config.yaml" \
  --config-us "$HOME/Library/Application Support/options-monitor/config.us.json" \
  --config-hk "$HOME/Library/Application Support/options-monitor/config.hk.json" \
  --output-dir /tmp/options-monitor-service
```

如果需要飞书长连接，额外加 `--include-feishu-ws`。launchd 不读取 shell profile，渲染器会把 env-file 通过 `OM_ENV_FILE` 写入 plist。

## Linux

Linux（`linux-x86_64`）提供默认 `uv` 安装与 systemd 受控部署入口；受管长期运行服务请使用显式 `--source` 安装并配合 `om update apply`。

仅源码安装的前置依赖以 Debian/Ubuntu 为例；默认 `uv` 安装无需预装系统 Python/Git：

```bash
sudo apt-get update
sudo apt-get install -y git python3.12 python3.12-venv
```

Python 需要 3.12 或更高版本；较旧发行版请先启用提供 Python 3.12 的受信软件源或升级发行版。

安装代码：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source

om setup check
```

如果这台服务器要跑 Feishu long-connection inbound：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source --with-server --with-feishu
```

生产服务 env-file 推荐放在：

```text
/etc/options-monitor/options-monitor.env
```

初始化模板：

```bash
sudo install -d -m 700 /etc/options-monitor
sudo test -f /etc/options-monitor/options-monitor.env || sudo install -m 600 configs/examples/options-monitor.env.example /etc/options-monitor/options-monitor.env
om settings doctor --env-file /etc/options-monitor/options-monitor.env
```

生产 runtime root 推荐放在：

```text
/var/lib/options-monitor
```

systemd 服务化使用：

```bash
om service render \
  --target systemd \
  --runtime-root /var/lib/options-monitor \
  --env-file /etc/options-monitor/options-monitor.env \
  --markets us hk \
  --accounts lx sy \
  --config-yaml /var/lib/options-monitor/config.yaml \
  --config-us /var/lib/options-monitor/config.us.json \
  --config-hk /var/lib/options-monitor/config.hk.json \
  --output-dir /tmp/options-monitor-service
```

如果需要飞书长连接，额外加 `--include-feishu-ws`。

## Manual Install

```bash
git clone https://github.com/liuxie066/options-monitor.git options-monitor
cd options-monitor
git checkout <release-tag>
python3.12 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt -c constraints.txt
```

如果已有 `.venv` 是 Python 3.10/3.11 或已损坏，launcher 会明确失败而不会绕到 shell 的其他 `python3`。确认该目录只包含可重建依赖后再重建：

```bash
rm -rf .venv
python3.12 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt -c constraints.txt
```

临时诊断或恢复时可以显式指定兼容解释器：

```bash
OM_PYTHON=/absolute/path/to/python3.12 ./om --help
```

可选依赖：

```bash
./.venv/bin/pip install -r requirements/feishu.txt -c constraints/server.txt
./.venv/bin/pip install -r requirements/longbridge.txt
./.venv/bin/pip install -r requirements/server.txt -c constraints/server.txt
./.venv/bin/pip install -r requirements/dev.txt -c constraints/dev.txt
```

## Layout

`scripts/install.sh` 使用统一的 release 目录布局：

```text
$HOME/apps/options-monitor/
  current -> releases/<resolved-release-tag>
  tools/
    uv/uv     # 仅当本机无 uv 且由安装器按固定 SHA-256 自动自举时创建
  releases/
    <resolved-release-tag>/
      .venv/
      om.install.json  # 仅默认 uv 安装写入（只读来源清单，供无 Git 版本检查使用）
      om
      SKILL.md

$HOME/.local/bin/
  om        -> wrapper execs $HOME/apps/options-monitor/current/om
```

默认 `uv` 安装与 `--source` 安装共用 `.venv/` 及 wrapper 布局（历史已安装的遗留 `om.runtime.json` 运行包仍由解释器选择逻辑兼容识别）。解释器选择先检查显式 `OM_PYTHON`，再检查遗留声明运行包，然后是已有 `.venv` 和系统候选。

初装不接管活动受管服务实例：检测到活动服务 profile 时，请使用[受控升级](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#远端自动升级)（`om update apply`），不要用安装命令代替服务升级。需要长期运行服务与 `om update apply` 受控升级的部署（如阿里云 Linux systemd 生产环境）请使用 `--source` 安装（或已初始化 Git 升级缓存）；非受管个人本机 `uv` 安装在同一代内置版之间可直接重新运行 `scripts/install.sh` 升级，但从旧外置 `position-advice` 版本同 `--prefix` 首次跨界到内置版时，`scripts/install.sh` 会在切换 `current` 前拒绝（原有 `om` 仍指向旧版），请先 `cd` 到已核验的新版本目录再执行 `cd <abs-new-release-dir> && ./om update apply --repo-root <abs-current-symlink> --runtime-root <abs-runtime-root> --target-version <version>`（旧 `current` 软链与运行根均传绝对路径，需具备源码/Git 升级缓存前提）；无该前提的纯 `uv` 个人部署请使用独立 `--prefix <abs-new-prefix> --no-install-cli` 安装，先 `cd <abs-new-prefix>/current` 再执行 `./om` 并指定独立绝对路径 `--runtime-root` / `OM_RUNTIME_ROOT`，勿从含旧 `src/` 的工作目录直接运行，在确认并重建 `close_advice.enabled` 前不要复用旧运行根或覆盖共享 `$HOME/.local/bin/om`。长期运行服务应使用 `current` 作为 repo root。
用户级 `om` wrapper 指向 `current`，所以升级后 `om` 会自动跟随新的 release。受管服务实例经 `om update apply` 从旧版本首次跨入 Stage 3+ 后，升级器不修改 `$HOME/.local/bin`；待确认不再回滚旧版本后，可由操作者手动移除已失效的 `$HOME/.local/bin/om-agent`。首次跨入 Stage 3+ 的新控制器迁移流程见[发布与升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#远端自动升级)。

在 `current` 实际切换前发生可恢复失败或收到 INT/TERM，安装器会恢复原有 wrapper，原本没有入口则移除本次新建入口；切换完成后保留新入口。恢复或清理失败会非零退出，并报告尚存备份的路径。已发布的失败 release 保留，普通重试仍拒绝已有 inactive target；确认后可沿用 `--force` 重建，活动 release 仍拒绝 `--force`。

新发布路径若发现初始 `current` 的链接文本已精确等于本次目标 release 路径（包括悬空链接），或无法读取初始链接，会在事务备份和发布前拒绝，保留原链接、入口与已有备份；已安装快路径保持原行为。上述恢复不保证覆盖 SIGKILL、断电或其他安装器/操作者并发修改现场。

## Safety Contract

installer 允许做：

- 在默认 `uv` 模式下复用本机 `uv`（或按固定版本与 SHA-256 自举私密 `uv` 至 `<prefix>/tools/uv/uv`）、下载/读取并校验目标稳定 Release 通用源码归档、在独占 staging 创建可搬迁 Python 3.12 `.venv`、安装核心运行依赖及按有效配置或显式参数选择的可选 SDK，并校验全部内置能力与零旧分发残留后发布
- 显式 `--source` 时 clone/checkout 目标 Release、创建 `.venv`、安装 requirements
- 更新 `current` symlink
- 创建或更新带 marker 的用户级 `om` wrapper，并在升级到不含 `om-agent` 的版本时清理指向同一 `--prefix` 的旧受管 `om-agent` wrapper（除非传 `--no-install-cli`）
- 输出下一步命令

installer 禁止做：

- 覆盖未知来源的同名 `om` 命令（除非显式传 `--force-cli-wrapper`），或删除非受管/其他前缀的 `om-agent`
- 写 `config.yaml`、`config.us.json` 或 `config.hk.json`
- 写真实 env-file 或 secrets
- 创建或启用 systemd/launchd timer
- 启动长期服务
- 连接 OpenD 或 Feishu
- 修改 `option_positions.sqlite3` 或任何交易/持仓状态

安装完成后的下一步是：

```bash
"$HOME/.local/bin/om"
```

无配置时进入首次配置；软件安装成功不代表账户连接或首次扫描完成。完整步骤见[首次运行指南](GETTING_STARTED.md)。
