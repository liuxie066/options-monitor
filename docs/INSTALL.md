# Install

这份文档只回答一个问题：怎么把 `options-monitor` 安装到机器上。

安装不会创建 runtime config，不会写 env secrets，不会启动 systemd/launchd，也不会连接 OpenD、Feishu 或修改 SQLite 状态。默认会创建用户级 `om` wrapper，方便从任意目录启动（旧 `om-agent` 入口已退役）。

OM 使用 **Python 3.12 或更高版本**。默认安装器通过 `uv` + 锁定 Python 3.12 消费通用 Release 源码归档与官方插件 wheel，不要求用户预装系统 Python、Git 或 Homebrew；显式 `--source` 安装另有前置条件。富途 OpenD 是独立程序，仍需用户按官方说明安装、登录。

## 默认安装（uv）与源码安装

默认安装（不加 `--source`）使用 `uv` + 锁定 Python 3.12 消费 `ubuntu-latest` 产出的通用核心 Release 资产（`options-monitor-<tag>.tar.gz`、`VERSION`、`om-schema.json`、`om-plugins.json`、`om-plugins.md` 与当前 Release 清单声明的纯 Python 外置官方插件 `.whl`；`position-advice` 已内置随 OM 安装升级，不再发布独立 wheel），由以下三个平台共用：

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
4. 通过 `uv --no-config venv --no-project --relocatable --seed --python 3.12`（离线模式省略 `--seed` 并加 `--no-python-downloads`）创建可搬迁虚拟环境，用 `uv pip install` 安装 `requirements.txt`（受 `constraints.txt` 约束；可选 `--with-server` 安装 `requirements/server.txt`），写入只读安装来源清单 `om.install.json`，并自动安装默认官方行情插件 `market-opend`。

本地/离线资产安装（`--asset-dir` / `--offline`）：
- 将目标版本的 `options-monitor-<tag>.tar.gz`（以及可选的 `options-monitor-<tag>.tar.gz.sha256`、`om-plugins.json` 与官方 `.whl`、预构建依赖目录 `wheels/`）放入本地目录后，可执行：
  ```bash
  bash /tmp/options-monitor-install.sh \
    --version "<release-tag>" \
    --asset-dir "/path/to/release-assets" \
    --sha256 "<64-hex-sha256>"
  ```
- 完全无公网环境可追加 `--offline`（隐含 `--no-bootstrap-uv`，要求显式 `--version`、本地已装 `uv` 或 `--uv PATH`、本机可用 Python 3.12、可验证的归档 SHA-256，以及预构建 `wheels/` 目录）。由于 `futu-api` 在 PyPI 以 sdist 分发，准备离线 `wheels/` 时请使用 `pip wheel -r requirements.txt -c constraints.txt -w wheels/` 预先编译生成完整 `.whl` 集合；`--offline` 下会直接从已通过 SHA-256 校验的归档内 `plugins/market-opend` 无网安装默认行情插件，无需联网访问 PyPI 或 GitHub API。

新 Release 发布后，正文状态区段在全部核心资产完成远端回读前可能短暂显示 `building`，全部核心资产的大小与 SHA-256 回读一致后标为 `ready`；若发布、回读或状态收尾失败，正文会标为 `failed`，请查看 Actions 日志并等待维护者重试。发布校验规则见[发布流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md#自动发布)。

默认安装解析最新稳定 Release，缺少目标版本资产、摘要不符或平台不受支持时会明确失败，不会自动改用旧版本或回退源码。已有同 tag 有效本地安装的重复执行走幂等校验快路径，无需重新下载。

如果部署受管长期运行服务（使用 `om update apply` 自动升级，如阿里云 Linux systemd 生产环境）或需要开发/源码可选安装参数（`--with-dev`、`--with-feishu`、`--with-wechat`、`--with-broker-futu`、`--with-broker-longbridge`；旧参数 `--with-position-advice` 保留兼容空操作），请准备 **Git、Python 3.12+ 和 venv 支持** 并显式指定 `--source`：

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

默认 `uv` 安装与 `--source` 均包含基础运行依赖，关闭的可选功能不要求配置凭证；如需服务端依赖可加 `--with-server`。外置官方插件统一通过 `om plugins install <id> --confirm` 管理，`position-advice` 为内置能力随 OM 安装升级；源码安装开发/打包参数（`--with-feishu`、`--with-wechat`、`--with-broker-futu`、`--with-broker-longbridge`、`--with-dev`）须配合 `--source`（`--with-position-advice` 保留兼容空操作，不修改配置）。例如安装含飞书消息能力的源码实例：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxie066/options-monitor/main/scripts/install.sh | bash -s -- --source --with-server --with-feishu
```

## 官方可选插件

OM 统一管理内置与外置官方能力，严格区分 **安装（installed）**、**可用（available / compatible）**、**业务启用（enabled）** 与 **运行就绪（ready）**：

- **内置能力**：`position-advice`（持仓止盈与移仓评估）已随 OM 内置安装和升级，不发布独立 wheel，不可独立安装或卸载；默认 `close_advice.enabled=false`，需在配置中显式开启。
- **外置插件**：官方 Release 按当前 `OFFICIAL_PLUGINS` 清单发布纯 Python `py3-none-any.whl`（如 `market-opend`、`broker-futu`、`broker-longbridge`、`pm`、`feishu`、`wechat` 及对应版本包含的其他官方外置包），以及 `om-plugins.json`、`om-plugins.md`。历史版本（如 v4.6.8 / v4.6.9–v4.6.122）仍以各自 Release 清单为准；清单绑定精确 OM 版本、tag、commit、Python >=3.12 及资产摘要，缺资产时拒绝，不退回其他版本。

源码版与完整运行包使用同一入口；添加外置插件时无需另行使用 pip、Git 或安装系统 Python：

```bash
om plugins list                              # 离线查看内置与外置状态
om plugins list --format json
om plugins install pm                         # 默认只预览（仅适用于外置插件）
om plugins install pm --confirm
om plugins install feishu --confirm
om plugins install wechat --confirm
om plugins uninstall pm                      # 默认只预览（仅适用于外置插件）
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

开发与 CI 的 `requirements/dev.txt` 显式安装外置本地插件包（`position-advice` 已内置于 OM 核心），保留全部自动发现回归；
缺包状态由隔离子进程验证，不跳过这些测试。

`install.sh --with-dev` 始终从下载的 release 根目录安装这些依赖，不使用调用目录中的
同名插件。源码 service upgrade 保留当前实例实际安装的 PM 扩展和 Longbridge SDK，
与配置是否启用无关；未安装或主动卸载的包不会因配置仍启用而补装。首次从内置 PM 的
旧版迁移时，仅为有效旧配置已启用的 PM 安装扩展。若目标是运行包且需要保留 pip 安装的插件或长桥 SDK，
升级在切换前拒绝；通过 `om plugins` 托管的能力另走官方资产迁移路径。缓存及切换前校验见
[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)；首次迁移必须使用含修复的新控制器，旧版自动升级器不能
自行获得目标 release 中的修复。

## 内置持仓建议（Position Advice）

`position-advice` 已随 OM 内置安装与升级，代码位于 `domain/domain/position_advice/`，不再需要单独安装外部 wheel 或 `pip install`。`om plugins list` 会将其明确标为内置，且不可通过 `om plugins install/uninstall` 独立装卸。

**内置不等于业务启用**：新配置中 `close_advice.enabled` 默认为 `false`，需在 `config.yaml` 或 `om close-advice configure` 中显式开启后才会执行止盈与移仓评估及通知；核心持仓风险监测由运行层独立开关 `core_risk_enabled`（默认 `true`）控制，与 `close_advice.enabled` 解耦。

安装器保留 `--with-position-advice` 作为兼容空操作（不触发额外安装，不要求 `--source`，也不修改 `close_advice.enabled`；仅在显式 `--source` 安装仍含旧包的历史版本时才走旧安装路径）。从旧插件化版本首次跨界迁移到内置版本时，同 `--prefix` 直接重跑 `scripts/install.sh` 会在切换 `current` 前安全拒绝（此时既有 `om` 仍指向旧版本，且 `./om` 会优先从当前工作目录解析 `src`）；须先 `cd` 到已核验的新版本目录再执行 `cd <abs-new-release-dir> && ./om update apply --repo-root <abs-current-symlink> --runtime-root <abs-runtime-root> --target-version <version>`（旧 `current` 软链与运行根均传绝对路径；默认预览不切换 `current`、不修改业务配置，可能按既有协议记录预览状态，核对后再加 `--confirm`；该路径要求可用的 Git/源码升级缓存前提）。无源码升级缓存的纯 `uv` 个人部署若需并行体验或切换，请使用独立 `--prefix <abs-new-prefix>` 并显式附加 `--no-install-cli`（避免覆盖共享的 `$HOME/.local/bin/om`），先 `cd <abs-new-prefix>/current` 再执行 `./om` 并配合独立绝对路径 `--runtime-root` / `OM_RUNTIME_ROOT`（勿从含旧 `src/` 的工作目录直接用绝对路径调用，也勿在核对并重建 `close_advice.enabled` 前复用旧运行根或 `~/.config/options-monitor/runtime-root`），详见[升级流程](https://github.com/liuxie066/options-monitor/blob/main/docs/RELEASE_PROCESS.md)。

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

- 在默认 `uv` 模式下复用本机 `uv`（或按固定版本与 SHA-256 自举私密 `uv` 至 `<prefix>/tools/uv/uv`）、下载/读取并校验目标稳定 Release 通用源码归档、在独占 staging 创建可搬迁 Python 3.12 `.venv`、安装运行依赖、安装默认 `market-opend` 官方插件并自检发布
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
