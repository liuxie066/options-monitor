# Install

这份文档只回答一个问题：怎么把 `options-monitor` 安装到机器上。

安装不会创建 runtime config，不会写 env secrets，不会启动 systemd/launchd，也不会连接 OpenD、Feishu 或修改 SQLite 状态。默认会创建用户级 `om` wrapper，方便从任意目录启动（旧 `om-agent` 入口已退役）。

OM 使用 **Python 3.12 或更高版本**。完整运行包携带私有解释器和运行依赖，不要求用户安装系统 Python、Git 或 Homebrew；源码安装另有前置条件。富途 OpenD 是独立程序，仍需用户按官方说明安装、登录，运行包不包含它。

## 运行包资格与源码安装

v4.6.9 已正式发布 `macos-arm64` 运行包。以下按[该版本实际 Release 资产](https://github.com/liuxie066/options-monitor/releases/tag/v4.6.9)及其 `.qualification.json` 回执列示；后续版本须核对各自资产，不能只看源码中的平台名或 VERSION。运行包自检不证明券商连接、服务运行或通知投递可用。

| 构建目标 | 实际运行包资格 |
|---|---|
| `macos-arm64` | v4.6.9 已发布；Stage 3+ 运行包纳入 `SKILL.md` 并执行解包搬迁、依赖导入、`om help`、`om --version --json` 与 `om --schema` 自检（历史 v4.6.9 产物以当时回执为准） |
| `macos-x86_64` | v4.6.9 未提供正式运行包；使用显式源码安装 |
| `linux-x86_64` | v4.6.9 未提供正式运行包；使用显式源码安装 |

当前锁文件 `scripts/runtime_bundle.lock.json` 的默认 `release_platforms` 为空（`[]`）：默认自动发版仅发布核心源码归档、`VERSION`、`om-schema.json` 及官方可选插件资产并标记 `ready`，不再默认构建或附带 `macos-arm64` 预构建运行包。三项平台的 CI 资格任务（含手动 `workflow_dispatch`）不等于正式运行包已发布；最低 OS 兼容声明也不等于该最低版本实机通过，不承诺所有 macOS/Linux 版本。

默认安装（不加 `--source`）要求目标稳定 Release 有精确匹配的 `options-monitor-<tag>-<platform>.tar.gz` 及可信 SHA-256。安装端需要 shell、HTTPS 下载工具 `curl`、`tar`、`awk`、`sed` 和 `sha256sum` 或 `shasum`，会先检查缺失工具。没有合格资产（含当前默认核心发版）、摘要不符或平台不匹配会明确失败，不会自动安装编译器、Homebrew 或切换源码路径。发布证据要求见[运行包发布资格](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#完整运行包的发布资格)。

新 Release 发布后，正文 **Runtime bundles** 区段在核心产物回读完成前可能短暂显示 `building`；默认发版（`release_platforms` 为空）在 13 项核心资产完成远端回读后直接标为 `ready`（并标明 `Release platforms: none (core release only).`，不附带运行包）。仅当按需启用 `release_platforms` 时，运行包才会在核心产物发布后异步构建并补挂，此时 `building` 表示运行包尚未就绪、`ready` 表示资格回执与 SHA-256 已齐全并完成回读；`failed` 表示核心发布、运行包构建或补挂失败，请查看正文中的 Actions 日志并等待维护者重试。

默认安装会选择最新稳定 Release，版本提示也可能先发现新版本；它们不会等待运行包补齐。需要下载运行包时，缺当前 tag 的包或必需摘要就明确失败；不会自动改用旧版本包或回退源码。请显式使用下方 `--source` 源码安装（或既有源码部署的 `om update apply`），或自行显式选择另一个已有合格运行包的 `--version <release-tag>`。已有同 tag 合格本地安装的验证复用不需要重新下载。

尚无合格资产时，若选择源码安装，须自己准备 **Git、Python 3.12+ 和 venv 支持**，并显式指定：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh -o /tmp/options-monitor-install.sh
bash /tmp/options-monitor-install.sh --source
```

这仍只安装已发布版本，不包含 `main` 上尚未发布的改动。固定版本追加 `--version <release-tag>`；开发 checkout 见 [Manual Install](#manual-install)。Homebrew 只是准备源码依赖的可选途径，运行包用户不需要它。

## Quick Install

确认目标版本已有本机平台合格运行包后，默认解析并安装最新稳定 GitHub Release，不安装浮动 `main`：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash

"$HOME/.local/bin/om"
```

安装器始终安装已发布版本，不安装 `main` 上尚未发布的改动；新 CLI 参数以所安装版本的 `om setup init --help` 为准。

产品运行包在构建时排除仓库开发指令 `AGENTS.md`、`CLAUDE.md` 和 `.agents/`（含嵌套目录），避免安装产品时将维护者的私人称呼和开发约定加载到用户 Agent。显式 `--source` 安装在 clone 后执行相同排除，也覆盖旧 tag；仅源码安装保留 Git 元数据供版本检查与升级使用。重复安装的已安装快路径不清理已有文件，开发者直接 clone 的工作区也不受影响。

源码新发布路径在创建 venv、安装依赖和加载该版本 Python 模块前，核对请求 tag 的提交与检出 HEAD 一致，
并验证顶层 `VERSION` 与请求版本相同；tag 缺失或版本身份不符即失败，保留既有 current 和 CLI。
轻量 tag 与注解 tag 均可安装。

产品运行包纳入仓库根目录 `SKILL.md`（供外部 Agent 发现原生 `./om` 用法），不包含已退役的 `om-agent` 与旧 `install_agent_plugin.sh`。`scripts/` 仅包含 `install.sh`、`python_runtime.sh` 和到期维护服务入口 `auto_close_schedule.sh`；构建脚本、锁定清单及其他维护脚本不随包分发。`tests/`、`release/`、`memory/`、`codex/` 和 `.devflow/` 也不纳入运行包。面向用户的功能说明文档保留；`docs/` 中明确排除 `CODE_HEALTH_REVIEW.md`、`DECISION_HISTORY.md`、`DECISION_HISTORY_PRD.md`、`AGENT_GETTING_STARTED.md`、`AGENT_INTEGRATION.md`、`AGENT_WIKI.md` 和整个 `reviews/` 目录。

安装输出会明确打印解析到的 release tag，例如：

```text
[install] resolved latest release: v<version>
```

需要复现、回滚或固定生产版本时，使用可审计的两步安装并显式指定 release tag：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh -o /tmp/options-monitor-install.sh
bash /tmp/options-monitor-install.sh --version "<qualified-release-tag>" --prefix "$HOME/apps/options-monitor"
```

将占位 tag 换成已确认有本机平台合格运行包的已发布版本，不代表任一历史版本已补发运行包。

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

运行包包含基础运行依赖，关闭的可选功能不要求配置凭证。源码安装服务端依赖可加
`--with-server`；飞书收发另加 `--with-feishu`，微信收发另加 `--with-wechat`。
例如安装含飞书消息能力的源码实例：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source --with-server --with-feishu
```

## 官方可选插件

v4.6.9 已正式提供 `market-opend`（OpenD 行情）、`broker-futu`（富途账户）、`broker-longbridge`（长桥账户）、`pm`（PM 接入）、`position-advice`（持仓评估与建议）、`feishu`（飞书收发）和 `wechat`（微信收发）七个 `py3-none-any.whl`，以及 `om-plugins.json`、`om-plugins.md`。v4.6.8 只提供其中后四个插件。实际可用项以所安装版本的正式 Release 清单为准；不能向 v4.6.8 安装这三个 Provider 插件。清单绑定精确 OM 版本、tag、commit、Python >=3.12 及资产摘要；缺资产时拒绝，不退回其他版本。

源码版与完整运行包使用同一入口；添加插件时无需另行使用 pip、Git 或安装系统 Python：

```bash
om plugins list
om plugins list --format json
om plugins install pm                         # 默认只预览
om plugins install pm --confirm
om plugins install position-advice --confirm
om plugins install feishu --confirm
om plugins install wechat --confirm
om plugins uninstall pm                      # 默认只预览
om plugins uninstall pm --confirm
```

以下 Provider 插件命令与默认选择从 v4.6.9 起提供，不能用于旧版：

```bash
om plugins install broker-futu --confirm        # 按账户需要安装
om plugins install broker-longbridge --confirm  # 先满足长桥 SDK 前提
```

这些版本的新安装默认安装 `market-opend`，不默认安装任何券商包。账户可分别选富途或长桥，行情来源独立选择；安装不改变配置。托管卸载不允许移除最后一个有效行情插件，券商可以全部移除。手工 pip 移除行情后，配置、诊断和历史入口仍可启动，但取行情必须先恢复所选插件。

长桥 SDK 沿用 `requirements/longbridge.txt` 的显式前提；托管安装和升级切换前会验证 SDK，缺失时拒绝并给出提示。源码安装器可用 `--with-broker-futu` 或 `--with-broker-longbridge`；后者同时安装固定 SDK 依赖。运行包缺 SDK 时不能向其内部补包。

`list` 只读本地状态，不联网。安装从当前 OM 版本的官方稳定 Release 获取清单，确认后仅下载所选 wheel；校验资产摘要、大小、包元数据、RECORD 和隔离导入，再原子发布安装目录。缺资产、版本不配套或校验失败会中止，不修改配置和已有安装。

飞书插件依赖 `lark-oapi`，用户无需另行安装 SDK。确认安装时复用目标解释器中已验证可用的 SDK，不强制降级；源码升级若目标解释器没有 SDK，先从上一 release 的有效托管插件回执中复制 SDK 依赖文件，核对摘要，并用目标解释器验证实际 API 和依赖兼容性。新副本独立于旧目录，清理旧 release 不会破坏新版本。没有可复用依赖或其与目标环境不兼容时，才优先使用可用的 uv（无需目标 venv 内有 pip），否则使用该实例的 pip，按 `constraints/runtime-bundle.txt` 下载到插件专属 `dependencies/` 目录。旧插件回执或文件损坏仍明确中止，不以重新下载掩盖损坏。依赖校验使用核心运行依赖 `packaging`，不依赖 pip 内部模块。安装失败不启用插件、不改源码 venv。需要下载时须可访问 Python 包索引；预览不复制或下载 SDK。运行包复用其已锁定的 SDK，缺失或损坏时拒绝安装，不向不可变运行包补包。微信无第三方依赖。

文件位于代码目录同级 `.om-plugins/<代码绝对路径摘要>/<插件名>/`，与运行包的不可变文件清单分离。安装选择属于这个 OM 代码实例，改变账户或运行目录不改变安装选择；新代码路径需由受控升级迁移选择。进程固定使用启动时的物理代码目录，切换 `current` 不会让旧进程改读新版本插件。直接搬迁代码后应重新检查安装状态。请以该实例实际运行用户执行安装和卸载，插件目录为该用户私有，不要用 sudo 改变归属。

安装不等于启用：PM 仍由 `portfolio_management.enabled` 控制，持仓建议仍由 `close_advice.enabled` 控制；消息渠道仍使用 `channels.feishu`、`channels.wechat_clawbot` 的总开关、收信和通知开关。命令不改配置、凭据、账本、历史报告或服务；已加载插件的进程需另行重启，新进程按需加载。损坏的托管安装可先明确卸载再重装。受控升级在切换前安装并校验目标版本的已选插件，目标资产缺失会保留当前实例；见[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

卸载先将安装原子移出加载目录，再清理文件；移出失败保留原安装，清理失败则明确显示已卸载及残留目录（JSON 为 `cleanup_pending`、`retained_directory`），这些残留不会被加载，不应误认作仍已安装。

回滚使用目标版本原有的插件选择，确认时先校验其 receipt 和实际加载，再暂存配置和切换代码；失败保留当前实例，不下载或迁移插件。仅预览时不加载插件。

已有 pip 安装会显示 `python_environment`，不由此命令覆盖或删除；先用原环境卸载，再改用官方托管路径。如果后来又通过开发依赖安装了同名 pip 包，托管卸载会明确拒绝，须先移除 pip 包，避免移除托管副本后又加载另一份。以下源码开发方式仍保留：源码包版本目前是 `0.1.0`，官方 wheel 版本跟随 OM VERSION，二者不能互作兼容凭据。

## 可选 PM 与长桥依赖

PM 普通安装见[官方可选插件](#官方可选插件)。以下 pip 开发方式及长桥 SDK 仅用于源码安装（安装器使用 `--source`）；不要向默认运行包的内置环境追加依赖。
使用**运行该 OM 实例的 Python 环境**安装；以下从源码根目录示例，不会开启配置、
写入凭据或连接外部服务。PM 源码包随仓库提供。

```bash
./.venv/bin/python -m pip install ./plugins/portfolio-management
./.venv/bin/python -m pip uninstall om-pm-plugin
```

PM 默认关闭，仅保留出金预留/核对现金流与非富途估值两类读取，不发送或补发成交刷新请求。安装后设置全局 `portfolio_management.enabled: true`；卸载前关闭 PM
及 `portfolio.holdings.enabled`。未安装时 `om help`、`om --schema` 与非 PM 功能可正常
加载；启用但缺包的 PM 请求返回 `PORTFOLIO_MANAGEMENT_UNAVAILABLE`。详情见
[配置契约](../CONFIGS.md#可选能力与长桥账户)。

长桥资产适配使用独立 SDK 依赖，默认运行依赖不安装它：

```bash
./.venv/bin/python -m pip install -r requirements/longbridge.txt
```

富途/OpenD 行情仍使用既有依赖。长桥 SDK 不在模块导入或 provider 选择时自动载入；
`broker-longbridge` 的托管安装及升级验证也要求 SDK 可用。SDK 安装不完成账号凭据绑定，也不证明连接和数据权限可用。

开发与 CI 的 `requirements/dev.txt` 显式安装八个本地插件包，保留全部自动发现回归；
缺包状态由隔离子进程验证，不跳过这些测试。

`install.sh --with-dev` 始终从下载的 release 根目录安装这些依赖，不使用调用目录中的
同名插件。源码 service upgrade 保留当前实例实际安装的 PM 扩展和 Longbridge SDK，
与配置是否启用无关；未安装或主动卸载的包不会因配置仍启用而补装。首次从内置 PM 的
旧版迁移时，仅为有效旧配置已启用的 PM 安装扩展。若目标是运行包且需要保留 pip 安装的插件或长桥 SDK，
升级在切换前拒绝；通过 `om plugins` 托管的能力另走官方资产迁移路径。缓存及切换前校验见
[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)；首次迁移必须使用含修复的新控制器，旧版自动升级器不能
自行获得目标 release 中的修复。

## 可选持仓建议

运行依赖默认不安装持仓建议包。普通安装见[官方可选插件](#官方可选插件)，支持源码版与完整运行包。以下仅为源码开发方式，
安装器 `--with-position-advice` 须配合 `--source`。使用该实例的 Python 从源码根目录安装：

```bash
./.venv/bin/python -m pip install ./plugins/position-advice
./.venv/bin/python -m pip uninstall om-position-advice-plugin
```

安装器也支持 `--with-position-advice`；安装不启用，需在配置中明确开启 `close_advice.enabled`。缺包不影响核心扫描启动及历史报告读取。开发/CI 的 `requirements/dev.txt` 安装此包并保留全部策略测试；缺包启动由隔离子进程覆盖。受控升级保留实际安装选择，并为旧内置建议已启用的实例迁移安装；主动卸载保持卸载。首次迁移仍须使用新升级控制器，见[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

## 可选消息渠道

飞书与微信分别安装，也可均不安装。每个包包括收发传输；核心 CLI、本地扫描、报告和历史读取
不要求消息包。Feishu Bitable 数据集成独立于消息插件。
源码版与运行包均可通过[官方可选插件](#官方可选插件)安装 `feishu`、`wechat`，两者可同时选择。
以下源码开发方式仍保留：安装器使用 `--source --with-feishu` / `--source --with-wechat`，
也可使用实例的 Python 从源码根目录安装或移除：

```bash
./.venv/bin/python -m pip install ./plugins/feishu-channel
./.venv/bin/python -m pip install ./plugins/wechat-channel
./.venv/bin/python -m pip uninstall om-feishu-channel-plugin om-wechat-channel-plugin
```

安装不启用；按 [配置契约](../CONFIGS.md#消息渠道) 设置各渠道总开关、收信与主动通知。
开发依赖安装两包，以保留完整回归；基础 server 依赖不再强制安装飞书 SDK。
缺包与配置关闭是不同状态，`om channel status` 分别展示。选择了消息插件的升级必须保留安装选择，
托管选择通过目标版本官方资产保留；pip 安装的消息包不能直接迁移进固定运行包，切换前拒绝。
首次迁移仍使用含修复的新升级控制器。

## macOS

macOS 提供本地手动运行和 LaunchAgent 入口；运行包资格按上表和实际宿主回执确认，不由入口存在推断。

以下前置条件仅用于显式源码安装，运行包不需要这些步骤：

```bash
xcode-select --install
python3.12 --version
```

Python 需要 3.12 或更高版本。

已有 Homebrew 时可用下列方式准备源码依赖；也可使用其他受信来源，无需为 OM 运行包安装 Homebrew：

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

Linux 提供 systemd 部署入口；运行包只按精确平台和版本验收，不把构建目标当作全部发行版支持承诺。

仅源码安装的前置依赖以 Debian/Ubuntu 为例；运行包无需安装系统 Python/Git：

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
./.venv/bin/pip install ./plugins/market-opend
```

如果已有 `.venv` 是 Python 3.10/3.11 或已损坏，launcher 会明确失败而不会绕到 shell 的其他 `python3`。确认该目录只包含可重建依赖后再重建：

```bash
rm -rf .venv
python3.12 -m venv .venv
./.venv/bin/pip install -U pip
./.venv/bin/pip install -r requirements.txt -c constraints.txt
./.venv/bin/pip install ./plugins/market-opend
```

临时诊断或恢复时可以显式指定兼容解释器：

```bash
OM_PYTHON=/absolute/path/to/python3.12 ./om --help
```

可选依赖：

```bash
./.venv/bin/pip install -r requirements/server.txt -c constraints/server.txt
./.venv/bin/pip install -r requirements/dev.txt -c constraints/dev.txt
```

## Layout

`scripts/install.sh` 使用 release 目录布局：

```text
$HOME/apps/options-monitor/
  current -> releases/<resolved-release-tag>
  releases/
    <resolved-release-tag>/
      .venv/
      # 源码安装使用 .venv；运行包改为：
      om.runtime.json
      runtime/python/bin/python3
      om
      SKILL.md

$HOME/.local/bin/
  om        -> wrapper execs $HOME/apps/options-monitor/current/om
```

运行包与源码安装共用该目录及 wrapper 布局；两种解释器目录不是同时必需。解释器选择先检查显式 `OM_PYTHON`，再检查已声明运行包，然后是已有 `.venv` 和系统候选。声明运行包但解释器或清单损坏时明确失败，不偷用系统 Python。

初装不接管活动实例；检测到活动部署时使用[受控升级](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#远端自动升级)（`om update apply`），不要用安装命令代替服务升级。升级在自身事务内物化新版本并切换 `current`，源码保持原路径，运行包使用已校验资产，不隐含转换安装类型。长期运行服务应使用 `current` 作为 repo root。
用户级 `om` wrapper 指向 `current`，所以升级后 `om` 会自动跟随新的 release。受管服务实例经 `om update apply` 从旧版本首次跨入 Stage 3+ 后，升级器不修改 `$HOME/.local/bin`；待确认不再回滚旧版本后，可由操作者手动移除已失效的 `$HOME/.local/bin/om-agent`。首次跨入 Stage 3+ 的新控制器迁移流程见[发布与升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#远端自动升级)。

在 `current` 实际切换前发生可恢复失败或收到 INT/TERM，安装器会恢复原有 wrapper，原本没有入口则移除本次新建入口；切换完成后保留新入口。恢复或清理失败会非零退出，并报告尚存备份的路径。已发布的失败 release 保留，普通重试仍拒绝已有 inactive target；确认后可沿用 `--force` 重建，活动 release 仍拒绝 `--force`。

新发布路径若发现初始 `current` 的链接文本已精确等于本次目标 release 路径（包括悬空链接），或无法读取初始链接，会在事务备份和发布前拒绝，保留原链接、入口与已有备份；已安装快路径保持原行为。上述恢复不保证覆盖 SIGKILL、断电或其他安装器/操作者并发修改现场。

## Safety Contract

installer 允许做：

- 下载并校验目标稳定 Release 的运行包，在独占 staging 解包、自检并发布 release 目录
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
