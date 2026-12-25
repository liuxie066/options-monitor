# Release Process

这份文档只面向维护者。

## 交付证据与阶段边界

发布、纯升级、新权限启用和业务写入分别核对授权及实际依赖；可选权限未批准不应阻断不依赖它的已批准步骤。未知状态先做有边界的核验，真实不可分离副作用缺少授权时只停止受影响步骤，不绕过拒绝。

等待评审或 CI 时可并行准备已授权的只读影响与备份方案；执行前重新核对提交、并行任务、工作区修改、磁盘和活动作业。保留独立 QA 及最终 head/base 的必需检查；本地证据可复用不表示不同提交的 CI 也可复用。

在现有交付记录中按阶段填写下列字段，不建立新的运行时存储：

| 字段 | 内容 |
| --- | --- |
| stage / status / reason | 请求、开发完成、QA、push、PR、CI、merge、发布、备份、重启或验收；未运行标 `not_run` |
| source / target_sha / run_id / attempt | 可回读的证据来源与精确执行对象，不记录凭据或业务明细 |
| requested_at / started_at / finished_at | UTC 时间；缺失为 `unknown`，不得从进度文案猜测 |

分别呈现执行、平台等待、用户等待及断连；重叠区间不能重复计入总墙钟耗时。安装子步骤的耗时不代替整段升级与验收。未知外部写入结果先读回，不盲目重试。

## 开发与发布分离

`main` 是下一个版本的可发布候选，生产环境只消费已经发布的 release tag，不追随 `main`。

每个完整开发单元应当：

1. 在独立分支实现并通过对应测试；
2. 在仓库 living design 文档或 Pull Request 中记录设计细节与决策点；
3. 在 `CHANGELOG.md / Unreleased` 中记录需要对外说明的变化；
4. 提交、推送并合并到 `main`；
5. 不修改 `VERSION`，不创建 tag 或 GitHub Release，也不升级生产。

积累到一个完整批次后再执行独立发布。默认可以按一个完整主题、2–5 个有意义的变化或不超过
一周的等待时间组成批次；生产阻断、安全问题和高严重度缺陷可以单独走 hotfix。

发布说明以人工确认的 `Unreleased` 为语义真源，不从 commit message 自动猜测或改写。
纯内部重构如果没有用户或运营价值，可以只保留在提交历史中。

## 产品包内容边界

`.gitattributes` 持有源码交付清单。正式源码资产和自动升级的 Git 缓存取包均使用
`git archive`，因此应用同一组 `export-ignore` 规则；新增仓库顶层目录不会自动进入产品包。
运行包构建器在原有解释器、依赖和源码白名单之外，也遵守这组导出规则。

保留业务源码、根目录 `SKILL.md`、八个官方插件的源码项目、运行及服务端依赖清单、约束、配置示例、服务和部署
资源、许可、版本记录及用户文档。`docs/architecture/` 下供程序读取的资源一并保留。
源码包的 `scripts/` 只保留 `install.sh`、`python_runtime.sh`、
`auto_close_schedule.sh` 和 `release_check.py`（已移除 `install_agent_plugin.sh` 与根 `om-agent`）；最后一项是源码自动升级切换前的实际校验依赖。
运行包继续依赖自身的 manifest 和资格校验，不包含该脚本，
插件仍通过独立 wheel 提供。

测试、CI、Git hooks、开发依赖、代码巡检、审查和计划材料，以及纯开发发布工具不进入安装包。
`release_acceptance.py`、`release_environment.py` 和 `release_preflight.sh` 留在维护仓库；
独立升级验收按本文流程从已审查源码暂存 collector，再使用目标 release 的解释器运行。
这组规则只控制分发，完整仓库仍供开发和 CI 使用。

发布前必须从实际源码归档解包，运行 `om --help`、`om --version --json`、`om --schema`、校验根目录存在 `SKILL.md` 且不存在 `om-agent`、目标 tag 的版本元数据
校验及 Bot 导入检查。回归测试另用真实本地 Git 镜像和归档覆盖自动升级取包，检查依赖清单
引用、插件项目和程序读取资源齐全；运行包测试验证导出规则与原有包清单边界共同生效。
源码包和运行包均保留决策历史的用户指南与产品合同，逐份检查所有随包 Markdown 的本地文档
链接；对未分发的维护文档和测试说明，保留标题与锚点，改为指向维护仓库。
标准发布测试计划还必须选中 workflow 结构测试，覆盖发布门禁、资产清单和失败收尾。

## 版本规则

- 稳定版：`MAJOR.MINOR.PATCH`
- 预发布版：`MAJOR.MINOR.PATCH-<label>`
- Git tag 必须带前缀 `v`

`VERSION` 是版本真源。

### 自动版本建议规则

发布意图写在 `CHANGELOG.md` 的唯一 `## Unreleased` 区段中。自动分类只接受以下三级标题和单行 bullet：

```markdown
## Unreleased

### Breaking Changes
- 删除或不兼容地改变公开契约。

### New Features
- 增加向后兼容的用户或运营能力。

### Improvements
- 改进已有功能的体验、性能、可读性、可靠性或操作效率。

### Bug Fixes
- 修复实际行为与预期契约不一致的问题。
```

推荐优先级：

- `Breaking Changes` 非空：`major`；
- 否则 `New Features` 非空：`minor`；
- 否则只有 `Improvements` / `Bug Fixes`：`patch`；
- `Unreleased` 为空或包含未知标题、普通段落、嵌套列表等无法归类内容：返回 `needs_input`，不猜版本。

分类边界：

- `New Features`：用户或运营人员可以完成以前不能完成的事情；内部新增类、字段或测试工具不自动算新功能。
- `Improvements`：已有行为本来正确，现在变得更清晰、更快、更稳定或更容易操作。
- `Bug Fixes`：修复已经存在的错误、遗漏、重复、错误计算或状态不一致。
- `Breaking Changes`：删除公开能力，或者以旧调用无法继续工作的方式改变命令、配置或工具契约。

历史版本中的 `Added` / `Changed` / `Fixed` 保持不变；新分类只用于 `Unreleased` 和未来版本。

先只读预览：

```bash
./om --json version update --bump auto --remote-name origin
```

工具会基于指定 remote 的最高稳定 tag、当前 Git 工作区和 `Unreleased` 返回建议版本与
`recommendation_digest`。确认建议后，原样带回 preview 的 base、target 和 digest：

```bash
./om --json version update \
  --bump auto \
  --apply --confirm \
  --remote-name origin \
  --recommendation-digest "sha256:<preview digest>" \
  --expected-base-version "1.3.0" \
  --expected-target-version "1.4.0"
```

apply 会重新计算证据；发生变化时返回 `stale` 且不写入。成功时只更新 `VERSION`，不会修改
Changelog、commit、push、创建 tag、发布 GitHub Release 或升级生产。正常发布还必须把
已确认的 `Unreleased` 内容移动到 `## <version> - <date>`，并保留一个空的 `## Unreleased`。手动
`bump=patch|minor|major` 与 `target_version` 流程保持可用。

手动与自动 apply 复用原子文本写入 owner：每次在 `VERSION` 同目录使用不同临时路径，
成功替换及失败清理只处理本次临时文件，保留既有 `VERSION.tmp`。多个已确认写入交错时
各自发布自己的暂存内容，最后一次成功替换决定最终版本。

---

## 准备发布

从最新、干净的 `origin/main` 开始：

1. 确认当前 `VERSION` 与远端最新稳定 tag 一致；
2. 检查从最新 tag 到 `main` 的所有提交，确认 `Unreleased` 没有遗漏、重复或错误分类；
3. 运行只读自动版本建议并由维护者确认 major、minor 或 patch；
4. 生成 `release/coverage/v<version>.json`，逐项完成 commit 与 Release Notes 的映射；
5. 将 `Unreleased` 移入日期化的目标版本段落，并更新 `VERSION`；
6. 渲染最终 Release Notes，确认只包含目标版本且分类顺序正确；
7. 运行发布前检查；
8. 在基于最新 `origin/main` 的 release 分支上，把 `VERSION`、`CHANGELOG.md` 和 coverage
   manifest 作为唯一的 `chore: release <version>` 提交；
9. 推送 release 分支，通过 Pull Request 合入受保护的 `main`，并等待必需检查通过。
   release PR 只能使用 rebase merge 或 merge commit，禁止 squash：GitHub 会把提交标题改写为
   `chore: release <version> (#PR)`，不满足发布门禁对 release commit 的严格命名。

Delta coverage manifest 不是从 commit message 猜 Release Notes。它先确定上一稳定 tag 和
当前 `HEAD`，生成完整 commit inventory，并复制已经人工维护的 `Unreleased` 条目。维护者必须：

- 为每条 `release_notes[]` 填入一个或多个对应的完整 commit SHA；
- 对确实没有用户、配置、runtime 或运营影响的 commit，在 `no_release_note[]` 中写完整 SHA
  和非空理由；
- 为每个 commit 在 `design_evidence[]` 中写入同一个完整 SHA，并至少附一个设计引用；
- 不得把有对外影响的 commit 归入 `no_release_note`；
- 如果审阅后 `HEAD` 或 Changelog 又变化，使用 `--refresh` 重新生成 inventory 并复核。

### Design evidence

`release_delta_coverage.v2` 对 `2.1.3` 之后的版本要求每个待发布 commit 都有设计证据。允许两类引用：

- reviewed HEAD 中已跟踪的稳定 Markdown，例如
  `docs/candidate_strategy.md#63-覆盖能力`；
- GitHub Pull Request URL，例如
  `https://github.com/liuxie066/options-monitor/pull/123`。

`docs/reviews/`、`docs/plans/` 和 `docs/gateflow/` 是阶段性过程材料，不能作为稳定 design 引用。
普通网页、未跟踪文件和 reviewed HEAD 之后才补入的文档同样会被拒绝。一个 design 可以服务多个
commit，但 manifest 中仍须逐 commit 显式登记：

```json
"design_evidence": [
  {
    "commit": "<full commit SHA>",
    "references": [
      "docs/candidate_strategy.md#63-覆盖能力",
      "https://github.com/liuxie066/options-monitor/pull/123"
    ]
  }
]
```

Design 或 PR 必须让 reviewer 能独立还原：问题与范围、约束和权威来源、采用的方案、关键决策点、
被拒绝的替代方案、风险/回滚边界和验证证据。门禁校验引用类型、逐 commit 覆盖及仓库文档在
reviewed HEAD 中的存在性；内容质量仍由 reviewer 明确确认，不能由 commit message 自动推断。

本门禁复用 release delta manifest，而不解析 commit body 或在本地预检时调用 GitHub API：manifest
已经是逐 commit 的发布审阅真源，并且必须支持离线、可复现验证。仓库 design 在 reviewed HEAD
校验实际文件；PR 引用只校验本仓库 URL 形状，PR 内容完整性由 reviewer 确认。v1 manifest 仅保留
到 `2.1.3` 的历史重验，之后的版本必须使用 v2，避免为旧 release 回填并改写历史证据。

准备 manifest：

```bash
TARGET_VERSION="1.6.1"
./.venv/bin/python scripts/release_delta.py --target-version "${TARGET_VERSION}"

# HEAD 或 Changelog 变化后刷新；仍然有效的映射会保留
./.venv/bin/python scripts/release_delta.py \
  --target-version "${TARGET_VERSION}" \
  --refresh
```

发布门禁会双向核对：上一稳定 tag 到审阅 `HEAD` 的每个 commit 都必须有 Release Note 处置和
design evidence，目标 Changelog 的每条 Release Note 也必须映射到 commit。审阅后最多只能再有一个严格命名为
`chore: release <version>` 的直接子提交，而且它只能修改 `VERSION`、`CHANGELOG.md` 和对应
coverage manifest；这可以阻止审阅完成后夹带代码。提交标题必须精确匹配，因此 release PR
禁止 squash 合并；使用 rebase merge 或 merge commit 保留原始提交标题。

Release Notes 预览：

```bash
VERSION="$(cat VERSION)"
./.venv/bin/python scripts/release_check.py \
  --tag "v${VERSION}" \
  --require-current-taxonomy \
  --require-delta-coverage \
  --render-notes-out /tmp/options-monitor-release-notes.md
```

输出分类顺序固定为：存在时的 `Breaking Changes`、`New Features`、`Improvements`、`Bug Fixes`；
空分类不输出。

---

## 发布前检查

先用只读 advisor 看本次变更建议跑哪些检查：

```bash
./.venv/bin/python scripts/release_test_plan.py --mode standard --base origin/main
```

它只读取 Git 变更信息和 `VERSION`，输出 JSON 计划，不执行测试、不写文件。任一 Git 发现命令返回非零退出码时，advisor 非零退出并向 stderr 输出失败命令和诊断，不生成不完整的 JSON 计划；有效零变更仍正常返回。可重复使用 `--changed-file <path>` 显式指定变更文件并跳过 Git 发现。`--mode fast|standard|full` 用来选择预检强度；如果命中 ledger/position/trade 等高风险路径，计划会显式要求完整 pytest。
开发和 PR 迭代阶段按 advisor 输出跑定向检查；完整 preflight 留到 release commit
定稿后集中跑一次，避免每次小修改重复扫全量 suite。

常规本地预检先跑统一入口：

```bash
make release-preflight ARGS="--full"
```

这会按快到慢的顺序检查：

- 当前 Python 解释器和 git 工作区状态
- 即将运行 full 或 focused 测试时，确认当前环境允许在 `127.0.0.1` 绑定临时监听端口
- 即将运行 full 或 focused 测试时，核对所选 Python 实际定位的全部本地开发插件：分发版本、加载路径、全部 `.py` 的文件集合和字节必须与当前 checkout 一致
- `VERSION` / `CHANGELOG.md` / tag metadata
- 上一稳定 tag 到当前版本的 commit-to-release-note coverage
- `docs/DEPENDENCY_GRAPH.md` 是否过期
- agent plugin focused tests
- 完整 pytest（传 `--full` 时），固定使用四个 worker、按文件分配；worker 崩溃不自动重启

插件环境检查复用现有解释器选择（包括显式 `OM_PYTHON`），只读，不自动安装依赖；失败时先按已经确认的 checkout 在该解释器环境重新安装对应本地插件，再重新预检。允许本 checkout 的 editable 安装，拒绝其他 checkout 的 editable 路径，即使当时字节相同。此检查仅绑定 Python 源文件，不证明 package data。可用所选解释器单独执行 `scripts/release_environment.py`，JSON 会记录 Git HEAD、解释器、实际 package 路径和摘要。只检查 metadata/dependency graph 的现有 `--skip-focused` 路径（不传 `--full`）不会要求全部开发插件，也不会执行新环境探针。

回环探针在依赖安装和 pytest 之前执行。如果 `socket.bind()` 返回
`PermissionError: [Errno 1] Operation not permitted`，preflight 会明确停止并提示使用允许本机
回环监听的非沙箱环境重新执行同一命令；它不会跳过或 `xfail` HTTP/模型调用链测试，也不表示
发布或远端升级已经开始。其他监听错误不会被归类为 sandbox EPERM，需要按实际错误处理。

如果只是想先看 metadata / dependency graph / focused tests，可省略 `--full`。如果需要在提交后确认发布 commit 没有额外本地改动：

```bash
make release-preflight ARGS="--full --require-clean"
```

展开后的手工命令如下：

```bash
VERSION="$(cat VERSION)"
./.venv/bin/python scripts/release_check.py \
  --tag "v${VERSION}" \
  --require-current-taxonomy \
  --require-delta-coverage
./.venv/bin/python scripts/generate_dependency_graph.py --check
./.venv/bin/python tests/run_smoke.py
./.venv/bin/python -m pytest tests/test_agent_plugin_contract.py tests/test_agent_plugin_smoke.py
./.venv/bin/python -m pytest \
  tests/test_config_yaml.py \
  tests/test_config_template_inheritance.py \
  tests/test_config_authoring_transaction.py \
  tests/test_runtime_config_identity.py \
  tests/*/test_service_deploy_*.py \
  tests/test_inbound_control.py \
  tests/test_setup_check.py \
  tests/test_cli_operator_commands.py
./om config init --account-label YOUR_ACCOUNT_LABEL --market us --us-symbol NVDA --symbol-strategy NVDA=csp --csp-max-strike NVDA=100 --dry-run --output /tmp/options-monitor-config.yaml --runtime-output-dir /tmp/options-monitor-runtime-config
./om config validate --source yaml --market us --config-yaml configs/examples/config.yaml.example
./om config validate --source yaml --market hk --config-yaml configs/examples/config.yaml.example
./om config build --source yaml --market us --config-yaml configs/examples/config.yaml.example --dry-run
./om config build --source yaml --market hk --config-yaml configs/examples/config.yaml.example --dry-run
./om --version --json
./om --schema
```

同时确认：

- `VERSION` 正确
- `CHANGELOG.md` 中存在对应版本段落
- `release/coverage/v<version>.json` 完整覆盖上一稳定 tag 以来的所有 commit 和目标版本所有
  Changelog 条目，并为每个 commit 附有有效 design evidence
- README、`SKILL.md` 与原生 CLI / Agent 文档没有明显过期命令
- 源码安装的通用版本检查读取远端 `origin` 的 Git tags；声明运行包的安装从清单绑定仓库查询已发布稳定 Release，不依赖宿主 Git。两者均比较本地版本，升级还须满足对应发布资产资格

---

## 升级独立验收与证据收尾

Linux/systemd 的源码安装可使用 `scripts/release_acceptance.py` 固定采集入口。先从已审查的 checkout 将脚本暂存到目标机器，再用目标 release 的 `.venv/bin/python -I` 执行；旧版本无需已经包含此脚本。传入稳定代码 symlink 和实际 runtime root，profile 固定读取该 runtime 下的 `service.profile.json`。此入口只读，不升级、不重启、不 reconcile，不提供 SSH 传输或凭据安装。

升级前，以当时 release 的解释器建立基线；升级完成后，改用新 release 的解释器验收：

```bash
"$OLD_RELEASE/.venv/bin/python" -I "$STAGED_SCRIPT" baseline \
  --repo-root "$STABLE_LINK" --runtime-root "$RUNTIME_ROOT" --output-dir "$BEFORE_DIR"

"$NEW_RELEASE/.venv/bin/python" -I "$STAGED_SCRIPT" accept \
  --repo-root "$STABLE_LINK" --runtime-root "$RUNTIME_ROOT" \
  --expected-version "$VERSION" --baseline "$BEFORE_DIR/baseline.json" --output-dir "$AFTER_DIR"
```

这些变量由本次交付确定；`OLD_RELEASE` / `NEW_RELEASE` 分别为切换前后的真实 release 目录，`STABLE_LINK` 保留服务安装时的 symlink 拼写。输出目录须不存在或为空，已有证据不会被覆盖。baseline 非零时不得把它用作有效基线。

采集复用目标 release 的插件清单、版本和服务健康 owner；记录 fresh health checks、pip check、当前服务属性及进程 cwd、带精确身份/结果校验的 `update verify --no-check-latest` 与只读 `service drift`、全部 installed timers、failed units，以及执行 verify 前保存的当前 upgrade status 指标。空 profile、空健康检查、坏 JSON 和缺行均不能通过。插件保留安装及 managed 选择；timer 保留基线中的 UnitFileState/ActiveState，包括故意 disabled 的已退役 timer。drift 的 warning 可保留，零 error 不授权丢失基线 timer。

一次采集产生 `acceptance-evidence.json`、`acceptance-summary.json`、`upgrade-comparison.json` 与带大小/SHA-256 的 `evidence-index.json`；摘要与对比不会重跑探针。凭据字段和 URL 查询参数在写盘前脱敏，不收集 journal 或保存原始 profile/env。基线旧指标未知时保持 null，不把两个未知 hash 视为相同；当前目标指标缺失会阻止通过。结果为 `passed` / `failed` / `missing_data`，退出码分别为 0 / 1 / 2；失败优先于缺少证据。超时属于失败，取消时尽可能保留脱敏的 incomplete 证据，须使用新目录重试。

首轮支持带升级基线及默认 profile 的 Linux/systemd 源码安装；launchd、完整 runtime bundle、自定义 profile 路径和首次安装仍沿用原交付验收。此工具不改变发布/升级授权，也不替代 apply 的退出结果。健康路径三分钟收尾仅为后续实际交付的观测目标，不是全局超时或已验证收益。

## 自动发布

合并到 `main` 的版本提交如果修改了顶层 `VERSION`，`Guardrails` workflow 会在 release plan
阶段解析目标 `v<version>` tag 与 `scripts/runtime_bundle.lock.json` 中的 `release_platforms`（输出 `has_release_bundles`）：
默认 `release_platforms` 为空（`[]`）时，自动跳过 `bundles` 任务（不触发或等待 `macos-15` runner）；仅当 `release_platforms` 非空时，才为同一 SHA 启动只读运行包构建与实际迁移资格验证，并与完整回归重叠。源码发布始终等待原有
完整回归门禁；门禁成功后，下游 release job 会自动：

- 读取 `VERSION` 生成 `v<version>` tag
- 精确匹配对应的日期化版本段落并严格校验新分类
- 使用完整 Git 历史验证 commit-to-release-note coverage，不接受漏项、无理由排除或审阅后夹带代码
- 渲染只包含目标版本的 Release Notes
- 重新校验 release metadata / coverage，并验证最终 source archive 中的 Python Bot runtime
- 先发布对应 GitHub Release：源码 tar.gz、`VERSION`、`om-schema.json`、八个官方插件 wheels 和 `om-plugins.json/md` 共 13 项核心资产可先下载，正文先标明 `building` 并执行核心回读
- 下游 `publish-bundles` 收尾任务等待 `guardrails`、`release` 和 `bundles`：当 `release_platforms` 为空（`bundles` 跳过）且核心发布成功时，直接对全部 13 项核心资产执行远端回读并更新正文为 `Status: **ready**`；当 `release_platforms` 非空且构建与核心发布都成功时，下载同次产物、完成完整资格校验并追加到同一个 Release，再回读资产并更新正文为 `Status: **ready**`

启用 `release_platforms` 时，运行包构建失败不会阻止已通过原有门禁的源码发布；收尾任务会跳过运行包上传、将 Release 正文标记为 `Status: **failed**` 并以非零退出阻断假绿。源码发布尝试出现含糊失败或收尾校验失败时，同样保留既有目标核验、更新 `Status: **failed**` 并非零退出。构建只用同 run、同 SHA 的资格产物，不复用其他 revision 的回归证据。

源码归档使用仓库 `.gitattributes` 的 `export-ignore`，排除 `AGENTS.md`、`CLAUDE.md` 和 `.agents/` 等开发指令。升级的 Git cache archive 使用同一规则；只有包含该规则的 tag 才会在归档时排除这些文件，历史 tag 不会被追溯修改。显式 `--source` 安装对新安装目录另行执行排除，覆盖旧 tag，详见 [Install](INSTALL.md)。

因此常规发布只需要把版本元数据改好，通过 Pull Request 合入 `main`；不需要再手动补打上同名 tag。
自动 release job 复用同一次 `Guardrails` 已通过的回归结果，不重复运行同一批 Python Bot
测试。普通开发提交因为不修改 `VERSION`，不会进入 release job。

如果 VERSION push 已触发发布但门禁失败，应先在 `main` 修复根因并重新完成 release delta
审阅与发布前检查，再从 GitHub Actions 手动运行 `Release from VERSION`。手动入口使用当前
`main` 的 `VERSION` 和提交 SHA，并以完整模式重新执行 metadata、coverage、测试、归档和发布步骤；
不得用它跳过失败门禁或从未审阅的提交补发 tag。

如果失败根因是 release PR 已被 squash 合并（release commit 标题带 ` (#PR)` 后缀），按以下
路径修复：把 manifest 的 `reviewed_head` 指向该 squash 提交并补 `no_release_note` 与 design
evidence，再用一个严格命名、仅修改 manifest 的 `chore: release <version>` 提交（父提交为
`reviewed_head`）建立新的发布边界；该修复 PR 同样必须用 rebase merge 或 merge commit 合并，
之后走手动 `Release from VERSION`。

### 官方可选插件资产

当前 Release 由 `scripts/build_plugin_wheels.py` 在临时源码副本中构建 PM、持仓建议、飞书、微信、OpenD 行情、富途券商、长桥券商和群查询 bot 八个纯 Python wheel；源项目版本不被修改，官方 wheel 版本跟随 OM VERSION。产物为八个版本化 `py3-none-any.whl`、`om-plugins.json` 和 `om-plugins.md`，清单及兼容说明绑定精确 OM 版本、tag、commit、Python >=3.12、文件大小和 SHA-256。不存在插件市场或第三方包发现。

PR qualification 构建并校验上述资产；release reusable workflow 构建、上传同一组资产，发布回读逐文件验证摘要、catalog、METADATA、WHEEL、RECORD 及兼容说明。校验 owner 为 `src/application/plugin_release.py`，不会安装或发布。v4.6.9 已正式发布七个 wheel 及清单；v4.6.8 仅发布其中 PM、持仓建议、飞书、微信四个 wheel。每次发布仍须以目标 tag 的实际上传与回读结果为准，不能从源码接线或本地构建推断发布成功。用户可用范围由[安装指南](INSTALL.md#官方可选插件)维护。

用户从 README 的[官方可选插件](INSTALL.md#官方可选插件)进入 `om plugins`。安装仅消费当前稳定版本对应的官方资产，预览不创建持久安装，确认安装不启用配置或改变服务。普通用户不必下载源码或向运行包内部 pip 安装。

### 完整运行包的发布资格

完整运行包构建、校验、安装和同类型升级路径已随 v4.6.8 发布，正式运行包仅提供 `macos-arm64`。每个新版本和新增平台仍须满足下述资格；源码 Release 成功不证明运行包已发布。面向用户的依赖及实际平台资格由 [INSTALL](INSTALL.md#运行包资格与源码安装) 持有。

构建 owner 为 `scripts/build_runtime_bundle.py`，使用 `scripts/runtime_bundle.lock.json` 固定各平台 CPython、运行/构建依赖来源与 SHA-256，输出：

- `options-monitor-<tag>-<platform>.tar.gz`、同名 `.sha256` 摘要文件；源码资产名 `options-monitor-<tag>.tar.gz` 保持独立。
- 同名 `.manifest.json` 与 `.qualification.json` 构建证据。包内 `om.runtime.json` 记录 schema、仓库、VERSION/tag/commit、平台、Python 来源/版本/摘要、依赖固定版本、文件清单摘要及许可路径。包中不含用户配置、密钥、报告或账本。

仅构建和本地自检，不发布的命令为：

```bash
./.venv/bin/python scripts/build_runtime_bundle.py --output <artifact-dir> --cache <build-cache-dir> --require-clean
```

发布构建要求干净且对应目标 commit 的源码。构建端可使用 Git/构建依赖；终端用户运行包无需系统 Python、Git、pip 或 Homebrew。源码复制边界排除所有层级的 `AGENTS.md`、`CLAUDE.md` 和 `.agents/` 开发指令。归档不含链接或特殊文件；校验版本元数据、清单、全部文件摘要与真实解包内容一致。保留第三方许可，不把开发 venv 复制成运行包。

资格必须使用真实包：移除原解释器/源码 staging 后，搬迁至含中文和空格的新路径，执行 `om help`、`om --version --json`、`om --schema`、核心/原生/服务端/Bot 依赖导入及私有解释器子进程，并严格校验清单含 `SKILL.md` 且不含已退役 `om-agent`。自检不得连接 OpenD、模型或通知，不启动服务或写业务数据。只有实际执行回执才能证明该宿主和平台通过；锁文件中的最低 OS 兼容声明、mock 归档、某一平台的通过，均不能替代其他目标的执行。

v4.6.9 的正式 `macos-arm64` 产物在 macOS 15.8.2 arm64 完成上述搬迁与自检，回执随 Release 发布。`macos-x86_64`、`linux-x86_64` 未随该版本发布正式运行包；CI 资格任务不能代替正式资产或最低 OS 实机验收。自阶段 1 解耦起，`scripts/runtime_bundle.lock.json` 的默认 `release_platforms` 为空（`[]`），默认发版不再强绑定 `macos-15` / `macos-arm64` 运行包；若后续重新纳入平台，发布仍需逐次核对实际回执与资产集合。

`.github/workflows/runtime-bundle.yml` 负责不发布的原生构建/搬迁及无用户 Git/Python 的安装验证，并继续保留手动按需 `workflow_dispatch` 与 `pull_request` 触发能力；其 `plan` 任务输出 `has_targets`，`build` 任务以 `if: ${{ needs.plan.outputs.has_targets == 'true' }}` 避免空 `release_platforms` 触发空矩阵错误。`.github/workflows/guardrails.yml` 在 `plan` 阶段读取 `release_platforms` 并输出 `has_release_bundles`（并由 `guardrails` 门禁强校验其为 `true` 或 `false`）：当 `has_release_bundles == 'false'`（当前默认）时，直接跳过 `bundles`，不启动 `macos-15`，源码 `release` 发布并回读 13 项核心资产后，`publish-bundles` 对 13 项核心资产再次远端回读并直接标记 `ready`；当 `has_release_bundles == 'true'` 时，才以 `release-platforms-only: true` 并行调用 `bundles`，并在 `publish-bundles` 下载同次产物、完整校验、`gh release upload` 追加到已有 Release 后回读并标记 `ready`。任何失败/取消均进入末尾失败收尾，更新 `failed` 并以非零退出码结束，防止假绿。收尾只查找原 tag 对应的 Release，不创建第二个 Release、不重打 tag。

#### 观察运行包状态与重试

Release 正文的 **Runtime bundles** 区段由 `.github/ci/runtime_release.py` 维护，绑定 tag、commit、发布平台及本次 Actions 日志链接；其他发布说明保留。三种状态含义如下：

| 状态 | 含义与可见资产 |
|---|---|
| `building` | 核心产物正在发布/回读；当 `release_platforms` 非空时，也表示运行包仍在排队、构建、资格校验或补挂，尚未确认就绪。此时不能宣称 Release 已完成终态核验。 |
| `ready` | 源码发布和核心产物回读成功。当 `release_platforms` 为空（当前默认）时，13 项核心资产已完成远端回读核对且正文标明 `Release platforms: none (core release only).`；当 `release_platforms` 非空时，全部拟发布平台的归档、`.sha256`、`.manifest.json`、`.qualification.json` 已通过完整本地校验且远端逐文件大小和 SHA-256 回读一致，正文提供相应下载链接。 |
| `failed` | 核心发布、运行包构建、资格校验、上传、回读或状态收尾失败（含取消）；本次未确认 Release 就绪，`publish-bundles` 落盘 `failed` 后以非零退出阻断假绿。可能有部分资产，不能仅凭单个文件存在就判断成功。 |

`publish-bundles` 在核心发布失败、资格任务失败或取消、或状态不一致跳过 `ready` 后，仍尝试更新 `failed` 并显式非零退出；上传或回读失败绝不能写成 `ready`。核心发布 action 已尝试但上传失败时，收尾同样查找绑定原 tag / commit 的公开 Release 并更新 `failed`，避免重发已有 Release 后留下假构建状态；不存在或仍为 draft 的 Release 不会被收尾任务创建或公开。如果整次 workflow 被强制终止，或 GitHub 不可用导致状态更新本身失败，正文可能仍停在 `building`；应查看所链 Actions 的实际终态，不把它当成已就绪。核心发布成功与整条发布 workflow 成功是两个阶段，后者还要求 `publish-bundles` 完成远端回读并落盘 `ready`。

补挂失败时，修复原因后在**原发布 run 选择 Re-run all jobs**。核心阶段重新发布正文后，状态会重置为 `building`；在这之前的排队和前置门禁期间，正文可能仍保留旧 `failed`，应查看原 run 日志。相同 tag 的资产可重传，完成后仍须回读。不要仅选 `Re-run failed jobs`：成功的核心 job 不会重跑，只读构建 job 不修改 Release 正文，因此重试期间会保留上次的 `failed`，不能用正文确认本次重跑已启动；最终成功回读后仍会更新 `ready`。整次重试避免这个状态窗口，且不需要给构建 job 增加写权限。单独手动运行 `Runtime bundle qualification (no publication)` 只产生 Actions artifacts，不会补挂 Release；不要为补包修改 `VERSION` 或打新 tag，也不要把跟随新 `main` 的 `Release from VERSION` 当成旧 run 的重试。

#### 两种发布校验模式

- 核心阶段：`scripts/release_check.py --tag <tag> --defer-runtime-bundles` 继续校验 VERSION、Changelog 和调用方要求的 taxonomy / delta coverage；成功返回 0 只授权核心阶段，输出 `[RELEASE_CORE_OK] ... runtime_bundles=pending (not validated)`。核心发布回读同样使用 `release_checks.py readback --defer-runtime-bundles`，仍要求全部 13 项核心资产（源码包、`VERSION`、`om-schema.json` 及完整官方插件集合），不宣称运行包校验通过。
- 完整运行包阶段：`scripts/release_check.py --tag <tag> --bundle-dir <artifact-dir>` 使用原完整校验：当 `release_platforms` 非空时拒绝缺失/多余资产、非普通文件/符号链接、坏摘要、来源不符及无效资格回执，通过输出 `[RELEASE_OK] ... runtime_bundles=ready (fully validated)`；当 `release_platforms` 为空时仅接受干净空目录，拒绝任何多余文件或非法项，通过输出 `[RELEASE_OK] ... runtime_bundles=none (no release platforms configured)`。两个参数互斥，不能通过 pending 模式掩盖不合格运行包。未指定这两个参数时仅检查 metadata，输出 `runtime_bundles=not_checked`。

`src/application/runtime_bundle.py::validate_publication_set` 仍绑定 tag、commit、平台、归档摘要、清单与实际资格回执，拒绝 dirty 构建、非普通文件/符号链接和多余/缺失资产。当 `release_platforms` 非空时，补挂前核对已有 tag / Release 身份，补挂后用 `.github/ci/release_checks.py::readback_runtime` 逐文件比对远端大小及 SHA-256（空平台调用 `readback_runtime` 会直接拒绝，防止零资产空校验）；当 `release_platforms` 为空时，由 `.github/ci/release_checks.py::readback_core` 远端回读全部 13 项核心资产与 tag/SHA 身份，最后更新正文并回读正文。源码接线和本地合成归档测试不能代替实际平台构建、资格执行或 GitHub 上传证据。

真实新手走查 U12 仍待参与者：须由未熟悉项目的人完成安装、账户选择和首份结果阅读，记录卡点及实际终态。Agent 的输入驱动 QA、mock SDK 或包自检只能证明各自技术边界，不能替代该验收。

### 发布工作区收口

Release worktree 只用于本地隔离；GitHub Actions 使用临时 checkout，不需要保留本地发布工作区。
只有在 tag、GitHub Release、target commit 和产物全部验证后，才可收口 release worktree。

收口前必须同时确认：

- worktree 没有已修改或未跟踪文件；
- `git merge-base --is-ancestor <branch> origin/main` 成功；
- 没有活跃任务继续占用该 worktree。

然后只按准确路径和分支名收口：

```bash
git worktree remove <exact-worktree-path>
git branch -d <exact-local-branch>
```

仓库启用 GitHub 合并后自动删除 head branch；这不会删除本地 worktree 或本地分支。
如果分支只能通过 `git cherry origin/main <branch>` 证明 patch-equivalent，而不是 `origin/main`
的祖先，不得自动使用 `git branch -D`；应单独审阅并确认。不得清理脏 worktree、
未合并分支、stash、所有权不明的任务，也不得用通配符批量删除临时目录。

---

## 远端自动升级

远端升级只消费已经发布成功的 GitHub Release tag，不追 `main`，不因用户要求升级而补做发布。源码安装的自动和显式目标都要求精确
`tag_name`、非 draft、有效的发布时间，以及上传资产：`VERSION`、
`options-monitor-<release_tag>.tar.gz`（例如 `options-monitor-v1.2.3.tar.gz`）和元数据资产 `om-schema.json`（兼容读取历史已发布版本的 `om-agent-spec.json`）。
所要求的资产必须均为 `state=uploaded` 且 `size>0`；GitHub 自动生成的源码下载链接不算上传资产。
这是发布资格 metadata 检查，不验证资产内容、digest 或其与现有 Git archive 的对应关系；源码物化仍走原有镜像归档流程。

**首次从 Stage 3 之前版本跨入 Stage 3+ 版本的迁移说明**：已发布的旧控制器内部仍硬编码校验 `om-agent` 与 `om-agent-spec.json`，无法直接由旧实例自身的 `om update apply` 或旧自动升级 timer 原地跨界。首次跨界必须复用下文“新升级控制器首次迁移”约定：将已核验的新版放入独立目录，以新控制器执行 `./om update apply --repo-root <current-symlink> --runtime-root <runtime-root> --target-version <version>`（先预览再 `--confirm`）。受管实例跨界后，待确认无需回滚到旧版本再由操作者手动清理 `$HOME/.local/bin/om-agent`。

源码安装的自动检查仍选择最高 SemVer Git tag；最高 tag 只有标签、为 draft 或资产未上传完整时，检查失败，
不会自动回退到旧版本。可显式指定另一个合格版本；确认执行时在锁内重新验证，即使目标目录已存在也不能绕过。
网络、超时、权限、限流、非法 metadata 或资产分页失败均关闭升级入口，不把不可用解释为没有新版本。
HTTP 404 表示 Release 未找到或不可访问，不能据此断言私库资源不存在。

GitHub 来源取自当前 checkout remote；已有升级镜像时以镜像对应 remote 配置为准，因此无 `.git` 的归档部署
仍可使用缓存来源。支持 `github.com` 的 HTTPS、`git@github.com:owner/repo.git` 和 SSH URL；
不推断 SSH host alias、非 GitHub 来源或重定向后的仓库，不自动迁移镜像配置。
资格查询固定访问 GitHub HTTPS API，公开仓库可匿名访问；若运行环境已有非空 `GH_TOKEN`，优先使用，
否则读取 `GITHUB_TOKEN`。私库可能需要对目标仓库具备 Contents-read 权限的 token，默认 token 不保证有权限；
不会借用 Git/SSH 凭据或新增认证配置流程。token 和 HTTPS userinfo 不写入诊断，HTTP 不自动跟随 redirect。
每次请求超时最多 10 秒，一次资格校验使用 30 秒 monotonic 预算、在每次请求前后检查，不自动重试。

运行包分支从已安装 `om.runtime.json` 绑定仓库和平台，使用 GitHub 稳定 Release 查询及精确命名运行包，不走 Git 镜像或依赖安装。下载验证 HTTPS 和 digest/摘要，解包后验证清单身份及完整文件摘要，并用私有解释器自检；声明运行包但损坏时不得回退系统 Python。现有目标也不能跳过验证；bundle→bundle、source→原源码路径，不隐式切换类型。缺资产、校验失败或不支持平台时失败关闭升级入口。

受管插件在切换前由**当前版本**的进程迁移到目标版本，所以旧进程必须能接受目标版本的官方插件目录。含此兼容（允许目录新增当前版本不认识的官方插件）的第一个版本不得同时新增官方插件，否则更早的已安装版本仍会被阻断；仍在更早版本且装有受管插件的主机，在目标版本已物化（例如一次失败尝试留下的 `releases/<版本>` 目录）后，用该目录自带的 `om plugins install <插件> --confirm` 把全部当前受管插件预装到目标版本，再重跑升级。该兼容只容忍新增：退役或改名官方插件仍会阻断更早版本的升级，需要单独的迁移路径。

推荐部署布局：

```text
/opt/options-monitor/
  releases/
    1.2.68/
    1.2.69/
  current -> releases/1.2.69

/var/lib/options-monitor/
  service.profile.json
  upgrade_status.json
  locks/upgrade.lock
  locks/upgrade.lock.guard
```

`upgrade.lock.guard` 保留稳定文件身份，供升级和回滚持有非阻塞 OS 互斥锁；它存在不代表升级正在进行。
确认执行的 `service cleanup` 也使用同一 runtime 的 `upgrade.lock.guard`，从重新读取 current、保留依据到删除和结果构造全程持锁。
忙时返回 `upgrade_locked` 且无删除，不修改持有者的 PID 或升级收据；释放后可重试，重读当前活动 release。
cleanup 预览保持只读、不创建转换锁，结果仅供参考。升级后的内部 cleanup 复用外层已持有的 guard，避免重复取锁。
省略 runtime 时 guard 使用 `/var/lib/options-monitor`；运行目录应与升级/回滚一致，权限失败明确拒绝执行。

`upgrade.lock` 保留原有 PID 诊断用途，正常释放时删除。所有采用此协议的转换共享同一 runtime 的 guard；
未修改的旧版本进程不遵守 guard，外部删除或替换 guard 也不在此互斥保证内。

confirmed 升级/回滚先取得该 guard，再绑定 current、版本、profile、配置和 rollback 状态基线；
持锁直到原有转换、失败补偿及读回、可选升级 cleanup 和终态状态写入尝试结束。
竞争失败只返回本次失败，不覆盖持有者的 `upgrade_status.json`，也不查询目标版本或 fetch；
未解析的隐式升级目标仍保留返回字段，`target_version`、`release_tag`、`target_dir` 为 `null`。
未确认的早退结果（无目标、已是当前版本、版本限制或缺失回滚目录）仅在短持同一 guard、
完整 status/profile 和 current 基线重验一致时保留原有状态持久化；忙、基线变化或无法证明一致时只返回当次预览。
正常 dry-run 不新增转换锁或 `upgrade_status.json` 写入，既有一次版本查询及其 cache 行为不变。
取消继续传播并释放 guard，不新增自动补偿；cleanup 或终态写入异常也继续传播，成功转换不会因此新增回滚。

回滚的显式 `--to-version` 和状态记录中的隐式目标使用同一准入检查：去除外层空白和可选小写 `v` 前缀后，
必须是规范的 `MAJOR.MINOR.PATCH`，可带非空、点分隔的 ASCII prerelease；数字段不允许前导零，
不支持 `+build`。解析后的目标目录必须严格位于 releases root 内，其可读 `VERSION` 去除外层空白后
须与选定版本完全一致。路径越界、目录或 VERSION 不合法时返回 `rollback_target_invalid`，在目标运行时检查、
配置暂存和服务操作之前停止；真正缺失的目录仍返回 `rollback_target_missing`。
这些检查同时适用于预览与确认执行；新增的 invalid-target 预览不写状态或取转换锁，确认拒绝只在持锁时记录失败。
原有无目标、缺目录预览的受控收据规则及 dry-run/confirm 边界不变。

升级检查只读：

```bash
./om update check \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor
```

发布或升级后的 compact 验证只读：

```bash
./om update verify \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --no-check-latest
```

`update verify` 汇总当前 symlink、版本、runtime config freshness、事件源配置、最近 upgrade status 和升级时保存的 service health 快照；`services.source=upgrade_status`，对应状态记录时间是 `upgrade.updated_at`，这不是当前 systemd live 查询。`--no-check-latest` 会跳过升级目标资格查询（包括 Git tag 和 GitHub Release），适合 release 已确认后快速复核远端状态。`upgrade.status` / `upgrade.last_status` 表示最近一次升级结果，`upgrade.has_status_record` 表示是否存在 `upgrade_status.json`；是否有新版本只看 `version.upgrade_available`。需要当前服务事实时，另行执行 `./om service drift --runtime-root /var/lib/options-monitor` 和对应 systemd 只读检查。

当 `service.profile.json` 声明 `deploy_user` 时，升级和回滚的预览、执行都要求当前有效 UID 与该系统用户一致。无法解析用户或 UID 不一致时返回 `deployment_user_check_failed`，在目标查询、锁和状态文件写入之前停止。请以部署用户运行整个命令。systemd 只读状态查询由该用户直接执行，服务变更沿用既有授权路径。不要用 sudo 包裹升级命令，以免原子替换后的配置归属 root。未声明部署用户的旧 profile 保留原有行为。

升级默认 dry-run：

```bash
./om update apply \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor
```

确认升级时才会物化目标版本：源码安装从本机 git cache 提取、准备 `.venv` 并安装 runtime/server 依赖；运行包下载、验证资产并使用随包解释器。随后仍校验新目录、从 profile 记录的 YAML authoring source 重建并校验 runtime config、切换 `current` symlink，并按现有受控服务流程对账及读回。生产执行仍须明确授权：

```bash
./om update apply \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --confirm
```

默认不自动跨 major；需要跨 major 时显式传 `--allow-major`。

在阿里云的 Linux/systemd 源码部署上，root 可使用单独安装的 `/usr/local/sbin/om-root-upgrade`。
发布源码归档提供 `scripts/om_root_upgrade.py`，核验官方归档后，安装为 root 所有、权限 0700 的入口。
无参数显示入口状态。传入 root 所有、权限为 0600 的 JSON 文件先预览，例如
`om-root-upgrade /root/om-upgrade-plan.json`。确认同一份清单后加 `--confirm`。
清单含 `from`、`to`、状态显示中的 `profile_sha256` 和 `files`。
`files` 的键是相对于 `/etc/systemd/system` 的改写路径，每项含现有文件的 `before` 和
已审阅目标内容的 `after` SHA-256。先准备并核验已发布的目标源码和解释器，升级入口复用
`liuxie` 的升级器，仅在本次执行期间代理清单内的修改和 systemd 重启。入口排除两套外部 OpenD。
使用本地插件包时，在根入口的计划中添加可选的 `"plugin_asset_dir": "/absolute/path/to/assets"`。
目录须可由部署用户读取。预览和确认使用计划中的同一路径，目标版本及已安装的根入口均须支持此字段。
如果预览要求新增、退役、启用服务或变更特殊文件权限，入口会在切换前拒绝升级。
旧版飞书凭据物化单元会触发额外启动，仅使用没有该单元改写的升级计划。
确认时入口在读取计划和重新预检前取得项目原有的升级锁。若 `runtime/locks` 已存在但
`upgrade.lock.guard` 尚未初始化，入口独占创建权限为 0600、归部署用户所有的 guard 后取锁；
已有 guard 和继承描述符仍须通过原有文件类型、所有者、链接数和文件身份校验。
预览不创建原生 guard，首次确认无需先运行升级或 cleanup。已在暂存期间持锁的 root 启动器也可通过
`--guard-fd` 传入对应描述符。入口在创建 OM 子进程前交还锁，由子进程按原流程立即竞争。
如果另一进程在交接时先拿到锁，本次确认将由原有升级锁检查拒绝。systemd 代理仅受理来自本次升级进程会话的请求。

service drift 仅将单元目录中的 `.service` / `.timer` 文件列入单元对账，
`.bak`、`.disabled` 等备份文件不会被退役。`--confirm` 只自动退役部署器明确管理的
产品单元，包括已停用的历史产品单元；账号专属 OpenD 名称按 profile 中显式记录的账号识别，
profile 更新保留原账号声明，不把渲染默认值变成退役归属证据。
未知自定义单元会保留在 `extra_installed_units` 和 warning 中，按 `manual_actions` 查看内容后人工判断。
与产品保留名称相同的单元仍按产品单元管理；停用或删除失败会报告 error，并可重试。
保留未知单元时，既有升级子进程会拒绝 CLI 的 warning 响应；该响应处理问题由 #510 跟踪。

升级会根据 `/var/lib/options-monitor/service.profile.json` 里的 `markets` / `config_paths` 重建 runtime config。profile 必须记录 `config_authoring.source=yaml` 和 `config_authoring.config_yaml`，升级时执行 `./om config build --source yaml --config-yaml <path>` 重建对应 market 的 runtime config。旧 profile 缺少 YAML authoring source 时会 fail closed；直接建立 `config.yaml`，再执行 `service render --config-yaml <path>`。切换 symlink 前缺失来源或 rebuild/validate 失败时会在 `upgrade_status.json` 写入 remediation。切换 symlink 后会再用 current symlink 重建/校验一次，保证 tick 看到的 runtime config freshness 与当前代码一致。

systemd 目标切换 symlink 后会执行 service drift reconcile：当前 release 的 `render_service_bundle()` 是期望状态，旧 profile 只提供账号、市场、env file、deploy user、Feishu WS、auto-upgrade 和已显式收编的 Feishu Agent credential 等部署意图。reconcile 会写入缺失的 systemd unit/profile 和 profile-owned helper/drop-in、修复 helper 模式、`daemon-reload`，并启用缺失 timer 或 credential oneshot。credential oneshot 还要求 `Result=success`。升级流程随后会用 reconcile 后的 profile 重启长期 service，并检查 `is-active` / `is-enabled`；Feishu WS 还会额外执行 `./om inbound feishu-ws --check`。`./om service drift --runtime-root /var/lib/options-monitor` 是同一逻辑的只读检查，`--confirm` 才会应用修复。

launchd 目标走同一升级事务中的平台分支：先读取原 loaded/enabled 状态，核对归属及目标定义，已加载任务须 bootout 并读回缺席后才加载目标；保留暂停状态，失败补偿使用原快照。未知归属、目标能力不足或服务回读失败必须明确失败。该源码路径和 fake-manager 测试不证明原生 launchd 服务升级已验收，仍需另行授权的目标环境证据。

**launchd 自升级边界：** 运行中的 `com.options-monitor.upgrade` 仅在完整 plist 与目标定义逐字节一致、入口为稳定 `repo_root/om` 时保留，让瞬时控制器完成本次升级和失败补偿。其他已加载任务仍须卸载、确认旧进程退出、发布目标定义并重新加载；最终读回核对完整定义、实例和启停状态。控制器定义变化、退役或入口不稳定会在切换前返回 `SERVICE_UPGRADE_BUSY`，须待该任务空闲后重试。隔离管理器已覆盖自动升级和失败补偿，原生 launchd 执行仍待实机验收；不由源码测试推断所有平台兼容。

`--no-restart-services` 只跳过长期 service 的 restart 和后续 health check，不会关闭 timer activation drift 修复。维护窗口如果已经显式暂停某个 timer，应同时传 `--preserve-activation-state`。升级器会在切换 symlink 前快照既有 systemd timer；原本 inactive、disabled 或 masked 的 timer 可以更新 unit/profile 并执行 `daemon-reload`，但不会执行 `enable --now`、`start`、`restart` 或 `unmask`。升级失败补偿复用这同一份快照。显式 rollback 也在切换 symlink 前采集一次快照，作为切换前的 fail-fast 闸门和结果中 `preserved_activation_units` 的来源；切换后由回滚目标 release 自己的 `om service drift --confirm` 重新采集快照并执行对账，两份快照不一致时在结果中记录差异。新增 timer 没有旧运行态，仍按 release 期望状态安装和激活。

```bash
./om update apply \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --no-restart-services \
  --preserve-activation-state \
  --confirm
```

独立执行 drift reconcile 时可使用同一保活语义：

```bash
./om service drift \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --preserve-activation-state \
  --confirm
```

该参数会在任何写入前读取 profile 并快照已管理 timer；状态未知时 fail closed。未传参数时，
`service drift` 继续使用严格的 `ensure-active` 默认策略。正确保留的暂停状态会记录在 `preserved_activation_count` 中，本身不构成告警；只有真实漂移、保留冲突或应用错误才会阻止成功。

Drift 的 `summary.ok` 表示是否存在阻断项，`status` 仍保留 `ok` / `warn` / `error`。仅有兼容提示或需人工审阅的自定义额外 unit 时，`status=warn`、`ok=true`，CLI 返回 0；自定义 unit 不会被自动停用或删除。预期 unit/profile 缺失或不一致、尚未退役的产品受管 unit、受管文件或运行态漂移、保留冲突和应用错误仍会返回失败。升级、回滚及凭据迁移使用同一个成功判据，告警详情仍保留在结果中。

升级或回滚失败补偿会先恢复 symlink 和升级前备份的运行时配置，再由恢复后的 release 校验 YAML 作者配置及运行时 JSON、对账服务定义，并按请求重启和执行即时健康检查。独立安装的新版本控制入口也遵循这条路径；补偿复用切换前的 timer 快照。配置恢复、旧版本校验或服务对账失败时，停止后续重启，返回 `compensation.ok=false` 和恢复指引，不能据此宣称已完整回滚。旧 release 缺少必要接口或仍将保留状态判为告警时也会明确失败，不降级跳过检查。

升级快照只恢复这次升级覆盖的生成配置，不会撤销之前独立执行的 YAML 或数据库迁移。如果快照已经与旧 release 不兼容，需要操作者从兼容备份恢复作者配置和生成配置，用旧 release 校验，再通过受控流程对账和恢复服务。`--no-restart-services` 只跳过重启及其健康检查，补偿前的配置校验仍须通过。

### Daily Brief 投递状态兼容边界

包含失败恢复补报功能的代码同时读取 `daily_decision_brief_delivery.v2` 和 `.v3`。
普通投递保持 v2，首次实际创建恢复补报绑定时才原子写入 v3，之后不得降级或丢弃补报记录。
v3 的最低兼容要求是读取并保留 `recovery_reports`、冻结投递内容及回执；仅支持 v2 的旧版本无法读取该状态。

运行环境一旦写入 v3，只能回滚到满足上述兼容要求的版本，不能将代码 symlink 切换成功视为完整回滚；
不得混跑只支持 v2 的旧进程，也不得用旧投递状态备份覆盖新增回执，否则可能丢失确认信息并重复发送。
升级配置快照不会迁移或撤销这项投递状态升级。发布及环境升级仍是独立授权边界，开发验证不代表已完成生产验收。

### Python Bot 目标与历史数据

受控升级与回滚只支持 Python Bot 目标。旧 Node/Pi 发布在安装依赖、切换服务或改写运行时数据前被明确拒绝；不再提供 Pi 存储迁移、反向转换或恢复旧 Node 运行时的路径。`om bot migrate` 只处理 Host schema，不接受 `--pi-db`；具体数据边界见 [Bot 设计](BOT_DESIGN.md#保留边界)。

历史会话数据库、迁移回执、未知历史目录及备份默认保留，不自动转换或删除；保留这些文件不表示它们是新版上下文来源或可激活的旧运行时。升级失败的补偿继续遵守前述原版本、配置和服务读回要求，不能借补偿路径启用旧 Node 目标。

存量主机如果仍使用 `/usr/lib/systemd/system/options-monitor-feishu-agent-credential.service`，首次升级到包含 repository-owned credential 资产的 release 后，必须用新 release 显式执行一次 `service drift` dry-run 和 `--confirm`。原因是升级进程由旧 release 启动，无法在同一次切换中可靠使用尚未加载的新 reconcile 逻辑。收编后 profile 会保留 `feishu_agent_credential` opt-in，后续手动升级、自动升级和回滚都按同一契约 reconcile。在旧 release 回滚窗口结束前保留 `/usr/lib` legacy unit，不由 drift 自动删除。

当 profile 已收编 Feishu Agent credential 时，升级后 Feishu WS 健康检查会在 `sudo` 进程内显式合并 profile 的基础 `env_file` 和 `feishu_agent_credential.runtime_env_file`。命令行只传文件路径，不传或输出明文凭据；这避免 `sudo` 清理父进程环境后出现假性 `missing Feishu app credentials`。

如果 systemd unit 使用 `User=<deploy_user>` 运行自动升级，`service render` 会在 profile 中标记 trade-intake 和 Feishu WS 等长期服务重启使用 `sudo -n systemctl restart ...`。服务器需要给运行用户配置最小 sudoers 授权，例如：

```sudoers
liuxie ALL=(root) NOPASSWD: /bin/systemctl restart options-monitor-trade-intake.service
liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl restart options-monitor-trade-intake.service
liuxie ALL=(root) NOPASSWD: /bin/systemctl restart options-monitor-feishu-ws.service
liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl restart options-monitor-feishu-ws.service
```

如果 release/config 已切换成功但服务重启失败，升级状态会写成 `upgraded_restart_failed`，并记录 `symlink_switched=true`、`config_rebuilt`、`restart_failed_services` 和 `manual_remediation`。这种部分成功状态不会让自动升级 unit 因已知的服务重启权限问题反复 failed；按 remediation 手工重启服务并补齐 sudoers 即可。

升级默认把下载缓存放在 `repo_root` 同级的 `_cache/`，也可用 `OM_UPGRADE_CACHE_ROOT` 或 `--cache-root` 覆盖。以下 Git/venv/uv 规则仅用于源码安装；运行包使用上文清单和资产物化分支。源码物料使用 `_cache/git/options-monitor.git`：首次 `git clone --mirror --origin origin`，后续 `git fetch --tags --prune origin`，再用 `git archive` 解包到目标 release，因此不会每次重新 clone 完整 tag 工作树。源码 release 目录不保留 `.git`；后续 `update check` 和确认升级会在当前 release 不是 git checkout 时从 `_cache/git/options-monitor.git` 读取 remote 与 release tags。

缓存内部固定使用 `origin`；`--remote-name` 只选择当前 Git checkout 的来源 URL。已有缓存缺少非空 `remote.origin.url` 时检查和物料提取会拒绝继续，不会猜测其他 remote。先人工核对缓存来源，再恢复其 `origin` 配置；程序不自动重命名或重建缓存。

Release runtime 依赖安装默认使用 `OM_UPGRADE_INSTALLER=auto`。宿主机有 `uv` 时，用当前运行的 Python 3.12+ 创建环境并通过 `uv pip install` 安装依赖。找不到 uv 或 uv 安装失败时，auto 模式回退到 pip。`OM_UPGRADE_INSTALLER=pip` 可直接选择 pip 路径，`OM_UPGRADE_INSTALLER=uv` 则在 uv 失败时中止。依赖下载缓存默认复用 `_cache/uv` 和 `_cache/pip`。只配置了 `PIP_INDEX_URL` 时，升级会把它映射为 uv 命令的 `UV_INDEX_URL`。

pip 路径在共享虚拟环境缓存未命中时，先用 `pip wheel` 按目标版本的约束统一准备基础、服务端及已选插件的依赖。备包复用 `PIP_CACHE_DIR`，也可通过 `PIP_FIND_LINKS` 使用已有 wheel。安装阶段只读取本次备好的本地 wheel，并执行 `pip check`。需要重新安装的源码插件也先构建 wheel，再离线安装到该 release 的插件目录。备包、安装或校验失败会中止升级，当前 release 链接留在旧版。

同机部署可由部署用户先运行 `python scripts/prepare_wheels.py --wheel-dir <共享目录> -- -r requirements.txt -c constraints.txt`，命令从目标源码目录执行，按实际选用的 server、插件和 SDK 追加依赖和约束。命令默认只从本地 wheel 目录备包。冷缓存可显式加 `--allow-index`，从配置的软件源补齐。每份准备完成的 wheel 原子发布，同名异内容会报错。请使用可信的本地依赖清单和软件源，源码插件本身仍在对应的 release 内构建。使用已验的本地 wheel 集执行离线升级时，为预览和确认传入相同的 `OM_UPGRADE_INSTALLER=pip`、`PIP_NO_INDEX=1` 和本地 `PIP_FIND_LINKS`，并核对控制器实际所需的 pip 和插件构建依赖。

确认升级时，用当前 release 声明的 Python 隔离读取 `om-pm-plugin`、`longbridge`
与 `om-position-advice-plugin`
安装元数据。已安装的 PM 扩展从目标 release 的 `plugins/portfolio-management` 安装，
Position Advice 从目标 `plugins/position-advice` 安装，Longbridge SDK 按目标
`requirements/longbridge.txt` 安装；pip、uv 及其回退使用同一选择。
安装选择与配置启用独立：未安装或主动卸载的包不会自动补装。内置能力迁移例外是旧 release
没有 PM 插件 `pyproject.toml`、仍有内置 PM 客户端时，沿 service profile 的有效 runtime
配置路径（无 profile 路径时使用 runtime root）读取既有 PM 开关，含受支持的旧别名；
已启用则安装新扩展，保持原能力。无法读取所需证据时中止，不把未知状态当作未安装。

旧 release 没有 Position Advice 插件 `pyproject.toml`、仍有内置
`domain/domain/close_advice.py` 时，按同一有效 runtime 配置路径读取布尔值
`close_advice.enabled`；已启用才迁移安装。没有有效市场配置，或所需配置缺失、损坏、
开关类型不正确时，在准备依赖和切换配置前中止。插件化版本主动卸载后，即使开关仍为
true 也不补装。首次安装可用 `scripts/install.sh --with-position-advice`，开发依赖也包含
该包；普通 runtime 依赖不包含它。安装不改写或启用 `close_advice.enabled`。

安装选择参与现有依赖缓存哈希；选择 PM 或 Position Advice 时另纳入相应包的
`pyproject.toml` 和 Python 源码，选择 Longbridge 时纳入其依赖文件。切换 `current` 前，
对新建或复用的目标环境检查包存在状态，验证 PM、Position Advice 版本与目标 release
一致并能经核心加载（Position Advice 包含策略和解释 API），验证 Longbridge SDK 导入；
不构建券商连接或读取凭据。失败时不切换当前实例，不删除复用的缓存环境，也不修改
旧实例的安装或配置。

消息渠道采用相同边界：源码升级分别保留 `om-feishu-channel-plugin` 与
`om-wechat-channel-plugin` 的实际安装选择，纳入目标包源码哈希并在切换前检查版本及导入。
旧内置渠道按有效配置及明确选择的收信服务迁移，不从凭据推断启用；插件化版本主动卸载后保持缺包。
渠道安装不写配置、不启用收发、不发送探测消息。运行包无法保留所选消息包时在切换前拒绝，
不自动切换安装形态。首次迁移仍须由下文的新升级控制器驱动。

上述 pip/uv 依赖安装和缓存保留用于源码 release。运行包的固定依赖清单不支持向内置环境追加可选包；
目标为运行包且需要保留 pip 安装的 PM、Longbridge 或 Position Advice 时，在切换 `current` 前拒绝升级并保留当前实例。

`om plugins` 托管的 PM、Position Advice、飞书、微信独立于 pip 选择，支持源码和运行包各自的同类型升级。
升级先校验旧代码实例的托管 receipt，再从目标 Release 安装精确配套 wheel，使用目标解释器验证，
成功后才允许切换 `current`、配置和服务。选择与功能开关独立，主动卸载保持卸载；坏 receipt、
缺目标资产或导入失败会中止，旧安装不被删除。外部插件目录不写入运行包 inventory 或依赖缓存。飞书复用目标环境中可用的 SDK；源码目标缺 SDK 时，确认安装按目标 release 约束将依赖暂存至插件专属目录，校验实际 SDK API、依赖与文件摘要后才激活。运行包缺 SDK 时拒绝，不修改其内置依赖。

当 Release 下载地址不可用时，可将目标版本的官方 `om-plugins.json` 和尚未在目标目录安装的托管 wheel
按发布文件名放入同一目录。可通过 GitHub 资产 API 获取这些文件。使用支持该选项的控制器预览：

```bash
./om update apply --repo-root <current-symlink> --runtime-root <runtime-root> \
  --target-version <version> --plugin-asset-dir /absolute/path/to/assets
```

核对预览中的目标版本和目录，再用相同参数加 `--confirm`。确认时会从 GitHub API 读取目标 Release
的已发布资产信息，验证本地清单和 wheel 的大小与 SHA-256，再进行原有 wheel 检查和导入校验。
指定目录后，从目录取所需插件资产。已在目标目录通过 receipt 校验的插件会复用。缺件、摘要不符
或导入失败均在切换前停止。目标源码或运行包的获取方式、其他依赖准备及发布元数据查询仍沿用原流程。

回滚保留回滚目标原有的安装选择，不下载、安装或迁移插件。确认回滚时，在暂存配置、切换
`current` 和操作服务之前，以目标解释器校验目标已有托管插件的 receipt 和实际加载；
坏 receipt 或导入失败会中止，即使选择不重启服务也不能跳过。预览只校验本地 receipt，不加载插件。
升级和回滚共用的托管插件批量校验限时 180 秒。校验进程禁止写入 Python 字节码，超时后仍可检查原样的插件目录。
切换后的飞书健康检查也单独限时 180 秒，以容纳托管飞书 SDK 的文件清单及导入校验。
对于支持 Provider 包的回滚目标，还以目标解释器校验其 pip 安装的 Provider、行情可用性和所需 SDK；缺失或不兼容时不切换、不补装。历史内置 Provider 目标沿用原合同。
`market-opend`、`broker-futu`、`broker-longbridge` 也使用同一官方管理路径；长桥 SDK 仍是显式独立前提，基础运行包自检不能替代其迁移资格。

Provider 首次迁移由下述新控制器驱动：旧固定目录尚无 `market-opend` 时，准备默认行情及有效账户配置所需的券商插件；无法读取必要配置时中止。已支持 Provider 插件的实例以实际安装选择为准，残留账户配置或 SDK 不会使主动卸载的券商复活。目标资产、导入、SDK 和默认行情在切换前校验，失败保留 current。历史四插件回滚保留目标原合同，不向其补装 Provider 包。

首次进入包含本修复的版本时，须由**含修复的新升级控制器**驱动旧实例。旧 release 的
`om update apply`（含自动升级 timer）仍执行旧代码，不会提前加载目标 release 的本段逻辑；
直接用它升级不能保证 PM、Longbridge、Position Advice 或消息渠道保留。发布后的迁移须先将已核验的新 release 源码
放入独立目录，以依赖兼容的 Python 环境运行其中的 `om update apply`，显式传入旧实例的
`--repo-root <current-symlink>`、`--runtime-root <runtime-root>` 和目标版本，先预览再确认。
该控制器会从旧实例环境读取安装状态，并从旧有效配置识别内置 PM/Position Advice；不要先切换 `current`
或先删除旧环境。本变更未回写已发布版本的升级器，也未验证旧自动升级链路的首次迁移。
飞书托管 SDK 的跨版本复用也由新控制器执行：目标解释器无 SDK 时，复制上一 release 的已验证依赖到目标插件独立目录，再用目标解释器校验；可复用时不重新下载 SDK。首次进入含此逻辑的版本同样需要新控制器，后续升级自动沿用。

源码升级的共享 venv 只缓存依赖，不缓存插件代码。依赖哈希输入包括根 `requirements.txt`、
`constraints.txt` 和它们的 `-r` / `-c` 引用链；启用服务器依赖时还包括 `requirements/server.txt`、
`constraints/server.txt` 及引用链，启用 Longbridge 时包括 `requirements/longbridge.txt` 及引用链。
选中的源码插件贡献 `pyproject.toml` 和存在的 `setup.py` / `setup.cfg`，不再贡献 `src/**/*.py`。
哈希仍绑定插件选择、Python 实现及主次版本、平台、架构和安装器模式。声明文件任何字节变化都会
使缓存失效；动态依赖不能使用这条仅按声明复用的路径。`pyproject.toml` 的静态依赖在构建共享 venv
时按根约束安装，插件本体随后以 `--no-deps --target` 安装进 release 的 `.om-source-plugins/<id>/site`。

插件复用校验包标识、声明版本、整个插件源目录指纹，以及安装回执列出的每个文件摘要和实际 distribution
元数据；指纹排除 build、dist、egg-info、pycache 等构建产物。当前目标已匹配则跳过；上一 release 匹配则复制
经验证的安装文件；变化或校验失败只重新安装该插件。目标解释器仍执行原有导入与能力校验。插件代码
逐 release 隔离，更新不会改写旧 release 的插件或共享依赖。托管 wheel 继续沿用 release 版本、wheel 摘要、
receipt 和实际导入校验，`preserve_managed_plugin` 不使用源码插件的跳过条件。`om plugins list` 将这类
源码安装标记为 `release_source`，`om plugins uninstall` 可停用本 release 的插件，包括损坏安装；安装文件先
重命名保留，随该 release 的正常清理回收。替换为托管 wheel 前需先卸载源码选择。

依赖哈希使用 v2 格式标记，因此历史缓存首次重建一次，防止复用仍混有旧插件代码的 venv；旧 16 位哈希
目录进入正常保留策略。成功升级收尾自动清理未保留的共享 venv，默认当前加最近两个其它缓存，并保护仍被
保留 release 引用的缓存；该策略在下面的 release 清理之后执行。配置及审计字段见 [配置契约](../CONFIGS.md#升级共享-venv-保留数)。
首次进入包含本改动的 release，旧控制器仍执行旧逻辑；通常从该 release 发起的下一次升级开始复用新缓存，
如需首次迁移也使用新逻辑，须按上文的新控制器方式驱动。

release 清理默认 dry-run，不删除文件：

```bash
./om service cleanup \
  --repo-root /opt/options-monitor/current \
  --releases-root /opt/options-monitor/releases \
  --runtime-root /var/lib/options-monitor \
  --cleanup-downloads \
  --cleanup-pip-cache
```

输出会列出当前 active release、将保留的 release、将删除的旧 release、将清理的缓存目录以及预计释放空间。默认 `--keep-releases 2`，即保留当前版本和最近一个回滚版本；小于 2 的值会被提升为 2。真正删除必须显式确认：

```bash
./om service cleanup \
  --repo-root /opt/options-monitor/current \
  --releases-root /opt/options-monitor/releases \
  --runtime-root /var/lib/options-monitor \
  --cleanup-downloads \
  --cleanup-pip-cache \
  --confirm
```

清理只处理旧 release 和显式允许的缓存，不会触碰 `/var/lib/options-monitor`、SQLite、`output*`、locks、runtime config、用户 overlay config、当前 active release 或最近一个 rollback release。未知历史目录及备份默认保留，含 `output_shared` 历史状态的 Python 发布目录也会保留；清理不再解析或验证旧 Pi 迁移回执，也不据此自动转换或删除历史数据。需要额外清理系统缓存时可加 `--include-apt-cache` 或 `--journal-vacuum-size 64M`。

正常升级成功后默认执行后置清理，CLI、定时升级和 Bot 升级采用同一默认策略：

```bash
./om update apply \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --confirm
```

后置清理只在升级成功、symlink 已切到目标 release、runtime config rebuild/validate 成功、active release 可确认且至少保留 2 个 release 时执行。默认保留当前版本及版本号最高的另一个 release，并额外保护本次升级前实际运行的 release；历史状态和未知归属目录沿用原保护规则，保留数可能超过 `--cleanup-keep-releases`（默认 2）。仅清理旧 release 和 `_downloads`，不清理运行数据、日志或 pip 缓存。升级失败或回滚不会触发清理；清理失败不回滚成功升级，单独记录到 `upgrade_status.json.post_upgrade_cleanup`。正常清理回执包含删除路径和文件字节数，后者不等同于磁盘实际空闲增量。

预览包含清理操作但不删除，`--cleanup-after-upgrade` 仅保留兼容；Bot 将清理选项冻结到待确认操作，缺少字段的旧待确认操作仍不自动清理。使用 `--no-restart-services` 时不自动清理 release，保留旧进程可能使用的目录，回执为 `status=skipped`、`reason=service_restart_required`。默认行为由发起升级的控制器执行，从新版本发起的后续升级才采用新默认。`--repo-root` 不是 symlink 字面路径时，确认升级会 fail fast，不会提前 clone 到错误的 release 布局。

回滚同样默认 dry-run：

```bash
./om update rollback \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor

./om update rollback \
  --repo-root /opt/options-monitor/current \
  --runtime-root /var/lib/options-monitor \
  --to-version 1.2.68 \
  --confirm
```

`./om service render --include-auto-upgrade` 会额外渲染每天北京时间 06:10 的升级 timer。这个开关是显式 opt-in；普通 `service render` 不会默认启用自动升级。自动升级部署应让 `--repo-root` 指向 `current` symlink，并让生产 config 位于 runtime root，例如 `/var/lib/options-monitor/config.yaml`、`/var/lib/options-monitor/config.us.json` 和 `/var/lib/options-monitor/config.hk.json`。使用 YAML authoring 时，render 命令要同时传 `--config-yaml /var/lib/options-monitor/config.yaml`，让 profile 后续驱动 YAML-aware rebuild。

---

## 手动打 tag（补发 / 重跑）

```bash
VERSION="$(cat VERSION)"
git tag "v${VERSION}"
git push origin main
git push origin "v${VERSION}"
```

如果需要补发历史版本，或者需要显式重跑 tag 驱动的发布流程，仍可手动打 tag。正式发布时 tag 必须与 `VERSION` 完全一致，只是多一个 `v` 前缀。

---

## 发布后关注点

- `./om --version --json` 与 `./om --schema` 输出是否正常
- 示例配置是否仍能通过 `./om config validate`
- 原生 CLI schema / 指南 / 内部 Bot 工具合同测试是否通过

## 同提交发布检查契约

三个项目发布入口（main 的 VERSION 变化、`v*` tag、手动 Release from VERSION）统一调用 Guardrails 编排。原生 `checks`、8 片 × 4 worker 完整回归及同 run/attempt 清单校验全部成功后，唯一 publisher 才可运行。原 focused 发布测试已包含于完整发现，独立 smoke、metadata、dependency graph、spec 与解压归档验证继续保留；不再提供跳过回归的 publisher 输入。

所有 checkout、VERSION、归档和发布目标绑定 `github.sha`。已有 tag 必须剥离到该提交；tag 入口不允许缺失 tag，main/manual 可在同一提交创建 tag。publisher 在变更前再次核验，发布后读回公开 Release、tag 和三个既有上传资产；同仓同 tag 的 publisher job 串行且不自动取消。

发布还要求项目明确声明的默认 CodeQL 来源：本仓库 workflow `273127082`、路径 `dynamic/github-code-scanning/codeql`、事件 `dynamic`、分支 `main`、同 SHA；最新 run（按 run_number/id）当前 attempt 必须完整包含成功的 `Analyze (actions)` 和 `Analyze (python)`。显示名 `Push on main` 不是身份判断依据。不得回退旧成功 run，也不得拼接不同 attempt；缺语言或部分重跑须完整重跑该工作流。读取错误和不完整数据关闭发布入口；未开始或排队可在原 15 分钟预算内等待，publisher 总超时 25 分钟。普通 PR/main 非发布 CI 不额外等待这个观察器。

只有实际 publisher runner 的内建 `GITHUB_TOKEN` 增加 `actions: read`，用于只读 Actions run/job API；reusable caller 声明权限上限，所有其它运行任务仍显式 `contents: read`。不新增 token、不读取管理员规则、不改 default CodeQL setup，也不允许取消或修改 CI。它是项目检查契约，不是动态平台规则或人类发布授权的替代。

CodeQL 跨工作流观察不是原子锁：最终读回后外部重跑或强制移动 tag 仍可能发生，后验核查不能撤销已经公开的内容。原 `softprops/action-gh-release@v3` 的内部重试和既有资产更新语义保留；本编排不承诺一次 HTTP 写入。action 失败或结果不确定时仍执行只读验收，不自动再次调用 action、删资产或撤回 Release；缺失/无法核实标为 unknown/incomplete，先核实再人工决定恢复。本次只用合成读取与结构测试，未实际发布；历史 tag 上没有此代码的 workflow 也不受新契约追溯保护。
