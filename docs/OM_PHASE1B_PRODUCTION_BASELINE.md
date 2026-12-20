# Phase 1b-0 实机验收基线与 Phase 1b-1 生产接线契约

本文固化阿里云实机已完成验收的 Phase 1b-0 沙箱基线、宿主机 UDS 协议转换与凭据注入代理契约（OpenAI `/v1/responses` ↔ DeepSeek `/v1/chat/completions`），以及 `src/application/analysis/` 精简生产核心（安全边界以 `dayu-research` 为上限，已移除 `trial_1b0/` 试验件、离线模拟层、`egress_guard` 与 `scope_manifest` 官僚层）。**状态说明（2026-12-21）**：阶段一 Linux 轻沙箱已在本分支实现并完成本地离线验证，尚未发布、部署或通过 ECS 实机验收；阶段二 macOS 未实现。PR #1534 补充的“当前生产实现”“目标架构（待实施）”章节保留为 2026-12-20 的线上部署与设计时点记录，其中“尚未实施”指该历史时点；当前源码契约以下文 §1A 为准，旧镜像实机证据不得作为新路径验收证据：

- `src/application/analysis/contracts.py`：严格 JSON 解码、UTC 规范化与轻量实名账户字面量防泄露检查（`reject_forbidden_literals`）。
- `src/application/analysis/weekly_export.py`：单账户周报数据导出与事实表构建（直接校验 `run.json`/`report.json`/`candidate_evidence.json` 并按账户/市场隔离快照）。
- `src/application/analysis/production_baseline.py`：Linux 轻沙箱 systemd 模板渲染与静态校验、宿主 Codex CLI 兼容检查及 `om.analysis.result.v1` 输出校验。
- `src/application/analysis/uds_auth_proxy.py`：宿主机 UDS 协议转换（OpenAI Responses ↔ DeepSeek Chat Completions）与 API Key 注入。
- `src/application/analysis/production_adapter.py`：Mode B 单任务宿主机执行器（默认开启，支持显式关闭回退安全拒绝）。
- `src/application/analysis/live_runtime.py`：宿主机 DeepSeek 凭据读取（零落盘）、私聊 `/prompt` 适配与周报 AI 分析编排。

## 当前生产实现：Mode B 平台支持边界

[OM 本体部署](DEPLOY_LINUX_MAC.md)支持 Linux（systemd）和 macOS（launchd）。**私聊 `/prompt` 与周报 AI 的 Mode B 生产执行仅支持 Linux + systemd**，还需下文的沙箱和 Runner。分析入口默认开启，macOS 上一旦进入 `default_systemd_executor`，执行器就返回 `ADAPTER_NON_LINUX_HOST`，不会退回宿主机直接运行 Codex。凭据等前置检查可能更早失败。周报 AI 失败不影响原始 `config_review` 产物和成功退出码。

第 1 至 4 节记录当前生产基线。Linux 实机验收使用只读 squashfs 根镜像（`RootImage`）和固定的 ELF64 Runner。[双端统一轻沙箱](#目标架构双端统一轻沙箱待实施)尚未实施。

### 现状对照：OM 与 dayu-research 网站执行 Agent

对照范围为 `dayu-research` 提交 `d253e34f888d` 的投研网站执行启动器 A 及其一次性 Agent。依据为 `dayu-research/README.md` 和 `dayu-research/src/website/` 下的 `README.md`、`launch.py`、`jobs.py`、`scheduler_bridge.py`。原常驻调度 Agent 不在比较范围内。

| 维度 | OM Mode B | dayu-research 网站执行 Agent | 差异来源 |
|---|---|---|---|
| 目标系统 | Linux systemd 单任务服务 | 网站启动检查 Darwin 和 `/usr/bin/sandbox-exec` | 平台依赖仅限各自的执行路径 |
| 外层沙箱 | `systemctl start --wait` 启动实例，systemd 限制身份、挂载、网络和系统调用 | `sandbox-exec -f` 加载按角色生成的 Seatbelt 策略，子进程继承限制 | 隔离机制随平台变化，放行范围由产品决定 |
| Runner 与启动 | 固定 Linux x86_64 musl Codex 0.128.0，校验 ELF 与 SHA-256。镜像默认入口 `/entry.sh`，`codex exec` 以只读、临时模式从 stdin 接收输入 | 安装时复制本机 `codex-agent-run`，任务用 `--provider`、`--cwd`、`--prompt-file`、`--no-persist --full-access` 启动。Full Access 仍受 Seatbelt 限制 | 二进制格式取决于平台，版本固定、封装与权限是实现选择 |
| 文件与 Home | 只读根镜像或根目录，屏蔽宿主 Home。只读 `/input`，结果写入 `/out`，`HOME=/out/home` | 清空继承环境后设置专用 HOME，按安装版本隔离 `CODEX_HOME` 和 `CODEX_SQLITE_HOME`。允许读写指定研究目录，不导入宿主会话、MCP、hooks 或插件 | 挂载与路径策略是平台机制，快照或研究目录是业务选择 |
| 网络与模型协议 | 私有网络内经环回桥接到 `/proxy/model.sock`。宿主 UDS 代理将 Responses 与 DeepSeek Chat Completions 双向转换，也支持原生 Responses 透传 | A 默认允许公网 DNS、HTTP、HTTPS。provider 需要本机 shim 时显式用 `--allow-local-port` 放行。独立调度代理只对接指定调度线程，不做模型协议转换 | 网络控制手段随平台变化，是否统一代理与转换由产品决定 |
| 凭据 | 宿主从 systemd 凭据或下文所列回退来源取密钥，转发时注入。沙箱仅持任务用 dummy token | `prepare_agent_home` 复制选定模型配置、规则及存在的 `auth.json`（0600）。执行身份与同权限工具之间没有凭据隔离 | 凭据存储接口随平台变化，工具能否接触凭据是设计选择 |
| 交互与工具 | 单轮交付，一次请求对应一份经校验的 `om.analysis.result.v1`。代理支持函数调用和结果回传，单任务默认最多 16 次代理请求 | 一次性 Agent 可按研究协议自主多轮调用工具、读写产物并给出最终答复。补充请求另启 Agent，沿用任务产物 | 产品定位决定交付形式。一次 JSON 交付可包含多次模型请求和工具调用 |

## 1. 1b-0 阿里云实机验收基线（已解除阻断）

以下仅记录此前阿里云实机验收通过的 **历史 squashfs 路径**，用于识别旧部署和回滚，不再是当前源码的固定真源；当前实现见 §1A。

- **固定 Runner 产物**：Codex `0.128.0` Linux `x86_64` musl，SHA-256 `ee37d1c34afdc84d4ede02e7593d968fb70e35f82780920a2fef861bf7c9f1d6`（历史 ELF64/SHA-256 校验已退役，当前宿主 Codex 发现与缓存兼容检查见 §1A）。
- **固定启动参数**：`--ephemeral --ignore-user-config -c history.persistence="none" -c skills.bundled.enabled=false`，并结合 `--skip-git-repo-check --sandbox read-only --output-schema /schema/result.json --output-last-message /out/result.json [--model <pinned>] -`；业务输入严格经 stdin 传入，禁止经 argv 传递或附加任何越权标志。
- **历史模式 B systemd 沙箱基线**（仅用于旧版本识别；当前渲染与静态校验不再接受下述镜像/私网指令）：
  - 模板名：默认 `om-analysis-modeb@%i.service`（支持通过 `unit_template` 配置 `om-analysis*@%i.service`，避免与模式 A `om-analysis@%i.service` 冲突）。
  - 身份与权限：`User=999`、`Group=988`、`UMask=0007`（确保沙箱在 `/out` 写出的 `result.json` 与临时子目录对同组 `gid=988` 可读可写，供非 root 宿主机用户读取与清场）、`NoNewPrivileges=yes`（对应内核 `NoNewPrivs=1`）、`CapabilityBoundingSet=`、`AmbientCapabilities=`、`RestrictNamespaces=yes`、`RestrictSUIDSGID=yes`。
  - 网络隔离：`PrivateNetwork=yes`、`RestrictAddressFamilies=AF_UNIX AF_INET`、`IPAddressDeny=any`、`IPAddressAllow=localhost`，仅通过沙箱内环回适配器桥接至宿主机 UDS `/proxy/model.sock`。
  - 系统调用过滤：`SystemCallArchitectures=native`，先声明 `SystemCallFilter=~@network-io @mount @reboot @swap @raw-io @debug io_uring_setup io_uring_enter io_uring_register`（Ubuntu 24.04 systemd 255.4 会静默忽略通配符 `io_uring_*`，静态校验显式拒绝 `io_uring_*` 防回退），再仅追加 `SystemCallFilter=socket socketpair bind listen accept accept4 connect getsockname getpeername getsockopt setsockopt sendto recvfrom sendmsg recvmsg shutdown`（两行顺序与清单均严格校验）。
  - 文件系统与进程隔离：默认使用只读 squashfs 镜像 `RootImage=/var/lib/om-analysis/worker.squashfs` + `RootImageOptions=root:ro`（同时保留可选 `RootDirectory` 兼容路径，二选一互斥）；`ProtectSystem=strict`、`ProtectHome=yes`；`jobs_host_root` 默认 `/var/lib/om-analysis/jobs`（同时支持 `/run/...`）；只读绑定 `BindReadOnlyPaths=<jobs_root>/%i/input:/input`，可写绑定 `BindPaths=<jobs_root>/%i/out:/out`，以及目录级 UDS 代理绑定 `BindPaths=<jobs_root>/%i/proxy:/proxy:norbind`（宿主机 `proxy/` 目录权限 `0o550`、`model.sock` 权限 `0o660`，避免 Linux VFS 下单文件只读绑定导致 `connect(AF_UNIX)` 报 `EROFS`，同时保持沙箱对 `/proxy` 目录无写权限）；为 `/out/tmp` 配置 `TemporaryFileSystem=/out/tmp:rw,nosuid,nodev,noexec,mode=0700,uid=999,gid=988,size=...`（按沙箱 UID/GID 显式指定挂载属主与权限）；`/proc` 启用 `ProtectProc=invisible` 与 `ProcSubset=pid`（即 `hidepid=invisible,subset=pid`）。
  - 入口与生命周期：`ExecStart` 默认对齐只读镜像内入口脚本 `/entry.sh`（支持配置只读根内受限绝对路径，禁止指向 `/out`、`/tmp` 等可写路径），可选带标准 Mode B 参数指向 `--socket /proxy/model.sock` 或直接执行受限入口脚本；`RuntimeMaxSec=175s`、`TimeoutStopSec=5s`、`KillMode=control-group`、`KillSignal=SIGTERM`、`SendSIGKILL=yes`、`FinalKillSignal=SIGKILL`、`Restart=no`。

## 1A. 阶段一 Linux 轻沙箱：当前源码契约（尚待 ECS 实机验收）

- **执行与输入输出**：不再使用 `RootImage`、`RootDirectory`、`PrivateNetwork`、`IPAddressAllow`、`/entry.sh` 或固定 ELF/SHA 锁。系统 `/usr/bin/python3 -I -B` 执行仓内纯 stdlib `src/application/analysis/worker_entry.py`。默认挂载点为 `/var/lib/om-analysis/mnt/{input,out,proxy,scratch}`；输入只读，`scratch/{home,codex,tmp}` 隔离 HOME/CODEX_HOME/CODEX_SQLITE_HOME/TMPDIR。worker 在 scratch 生成结果，再在 out 同一文件系统原子发布 `result.json`；out 不允许任何其它产物。runtime.json 仅交接任务元数据、dummy token 与 Codex argv，目录和端口由已安装 unit 的 CLI 参数决定，worker 负责将 schema/临时结果限定在这些目录内。
- **Codex 单一配置来源**：`ProductionAdapterConfig.codex_bin` 为唯一可选覆盖；未配置时按非空 `OM_ANALYSIS_CODEX_BIN` → `shutil.which("codex")` → `/usr/local/bin/codex` 发现。空白环境变量按未设置处理。npm 的 vendor、nested/hoisted `@openai/codex-linux-*` 原生路径均支持；`/home`、可写任务入口、占位符及非绝对路径不接受。缓存以 realpath/device/inode/mtime/size 为键，启动前检查 `--version` 与 `exec --help` 必需参数；Linux 目标文件须可由 uid999/gid988 读取、执行。推荐 root 管理的 `/usr/local/bin/codex` 或系统 npm native 路径，不能依赖 nvm/个人 Home。
- **安装的 unit 决定 Python 与路径**：运行时仅 `systemctl start --wait` 已安装模板，不会安装或消费内存中的 service_unit_text。改变 `python_bin`、`worker_entry_path`、mount_root、jobs/proxy 根或桥接端口，必须重新渲染、校验并安装对应 unit，然后由有权限的部署流程 daemon-reload。`OM_ANALYSIS_PYTHON_BIN` 仅空白或默认 `/usr/bin/python3` 可接受；其它值明确拒绝，不能作为运行期热切换。更改模板名也必须安装该模板并保持已有 sudoers 匹配。
- **文件系统边界**：`ProtectSystem=strict`、`ProtectHome=yes`、`PrivateTmp=yes`，任务 jobs 根与独立 proxy 根必须存在且在 `InaccessiblePaths` 中屏蔽，只有 `%i` 的 input/out/proxy 绑定到固定挂载点；独立 proxy 位于 jobs 子树时由 jobs 屏蔽覆盖。宿主敏感目录使用 `-` 可选前缀，缺失时忽略、存在时屏蔽，兼容 runtime-files 与 load-credential-encrypted。非 root 宿主用户仍须 gid988；worker 为 uid999/gid988、UMask0007。scratch 为64M tmpfs；不新增只读路径默认文件依赖。
- **系统调用与网络**：单行 `SystemCallFilter=~@mount @reboot @swap @raw-io @debug io_uring_setup io_uring_enter io_uring_register`；继续拒绝 `io_uring_*` 通配符。`RestrictAddressFamilies=AF_UNIX AF_INET`；`IPAddressDeny` 覆盖 RFC1918、100.64.0.0/10、169.254.0.0/16、其它保留 IPv4 与 `::/0`。`SocketBindDeny=any`，TCP bind 仅18440–18447；另有无端口限定的 `SocketBindAllow=ipv4:udp`，以允许 musl DNS 显式 bind 源端口0；UDP 目的端口仍由 nft 限为公网53。UDS 不走 IP 规则。
- **第二道网络防线是必装项**：`deploy/systemd/om-analysis-egress.nft.template` 只将明确 uid999 的 IP 包跳入子链，避免影响其它 UID/无 socket 内核包；先丢弃全部 IPv6，再允许已有连接、127.0.0.1:18440–18447，丢弃私网/其余回环，仅放公网53与TCP80/443。规则文件以单事务重建其自有表，重复加载不追加旧规则。
- **取消与收口**：`RuntimeMaxSec=175s`、`TimeoutStopSec=5s`、`KillMode=control-group` 保留。worker 收到 SIGTERM 后回收直接子进程，优雅等待最多3s后强杀，为5s unit截止线预留余量；handler 不抛异常以免中断 finally。模型失败不破坏原始周报。

### 阶段一上线硬前置与验收清单

1. **先准备只读公网 DNS 源文件** `/var/lib/om-analysis/resolv.conf`（root 管理、0644），如 `nameserver 223.5.5.5` 与 `nameserver 119.29.29.29`。它是无条件 BindReadOnlyPaths 的源文件，缺失会在 Python 启动前报 **226/NAMESPACE**。不得使用被阻断的 `127.0.0.53`、阿里云内网 DNS `100.100.2.136`/`100.100.2.138`。同时准备根目录与空挂载点、受控 Python/worker/Codex 安装及 jobs/gid988 权限。
2. **必须加载并开机持久化 nft 表**：由 root 将模板安装到 `/etc/nftables.d/om-analysis-egress.nft`，让主 `/etc/nftables.conf` include 它，由 `nftables.service` 管理。部署核验 `nft --check -f`、加载文件、`nft list table inet om_analysis_egress`，并核验重载/重启后仍生效。不能只把文件放在磁盘上。systemd IPAddressDeny 故意不封整个回环，**漏装/丢失 nft 时 OpenD 127.0.0.1:11111、PM 和其它本机端口会暴露，公网端口限制亦失效**。适配器没有运行期 nft 自检，上线验收缺一不可。
3. **安装匹配的 unit 并重新验收**：`systemd-analyze verify`；实测 jobs/独立 proxy InaccessiblePaths 与任务 BindPaths 挂载次序；测试缺失可选凭据目录仍能启动、存在时拒读；验证 musl Codex/UDP DNS bind0解析成功、非53 UDP和非白名单TCP拒绝；核验其它UID/无socket内核控制包零副作用、全部IPv6与内网/元数据/OpenD/PM拒绝，公网DNS/443与UDS可达。拒绝必须是真阻断，不能以 ECONNREFUSED 冒充。
4. **业务与回滚**：真实 /prompt、周报、取消/超时、凭据隔离、SHA互证和 jobs零残留；切换前保留旧release、worker.squashfs与旧unit备份，失败恢复旧unit/release并撤回轻沙箱nft表，核验60秒回滚。代码/离线mock通过不代表已完成ECS验收。允许公网直连仍保留脱敏输入外传风险；macOS/Seatbelt/Keychain不在本阶段实现范围。

## 2. 宿主机 UDS 协议代理与 API Key 注入边界

对应实现 `src/application/analysis/uds_auth_proxy.py`（仅保留协议转换 + 凭据注入，不内置 `SO_PEERCRED`/cgroup 校验、客户端 Header 白名单、入参顶层键白名单、重型正则出域扫描、强制 `instructions` 替换或安全导向洗工具）：

- **连接与鉴权边界**：
  - 宿主机监听单任务 UDS（默认权限 `0o660`）；沙箱仅持有单任务一次性 `dummy` token（常时间比对，可选关闭）；真实上游凭据仅在转发前由宿主机 `credential_provider` 回调按次注入请求头，绝不进入沙箱、日志、错误响应或审计记录。
  - 客户端多余 HTTP Header 与未知 Responses JSON 顶层字段均安静忽略，不报错拒收；转发上游时直接组装干净的 `Host`、`Content-Type`、`Content-Length`、`Authorization`、`Accept`、`Connection: close`。
  - 支持 `Content-Length` 与 `Transfer-Encoding: chunked` 请求体读取。
- **出域传输安全约束**：
  - 仅允许 `POST /v1/responses`，拒绝 `CONNECT`、非 `POST` 方法与其他路径。
  - 校验模型白名单（并支持 `upstream_model_override`）、上游 HTTPS 域名白名单（默认 `api.deepseek.com`、`api.openai.com`）、TLS 1.2+ 证书与主机名校验、DNS 解析禁私有/环回/链路本地/保留 IP、禁 `3xx` 重定向、零自动重试、单任务请求次数上限与截止时间。

## 3. OpenAI `POST /v1/responses` ↔ DeepSeek `POST /v1/chat/completions` 协议转换契约

在 `src/application/analysis/uds_auth_proxy.py` 中，宿主机代理按上游协议区分两种模式：

1. **DeepSeek `/v1/chat/completions` 双向协议 shim（`provider_protocol="deepseek_chat_completions"`）**：
   - **请求翻译（`translate_responses_to_deepseek_chat`）**：
     - `instructions` 原样作为前置 `system` 消息透传；`input` 支持字符串及消息/工具条目列表（`developer` 映射为 `system`，`function_call` 归并到对应 `assistant` 消息的 `tool_calls`，`function_call_output` 映射为 `role: "tool"` 消息，其余 Responses 专属条目如 `reasoning` 安静跳过）。
     - **工具兼容翻译**：标准 `type == "function"` 工具（兼容 Responses 扁平格式与嵌套格式）翻译为 DeepSeek Chat Completions 标准 `{"type": "function", "function": {"name", "description", "parameters"}}`；非 `function` Responses 专属内置工具（如 `custom` / `apply_patch` / `web_search` / `view_image`）在协议映射时安静跳过（不报安全错误、不强塞 `tool_choice="none"`）；当有效函数工具列表为空时省略 `tools`/`tool_choice` 字段，避免 DeepSeek 返回 HTTP 400。
     - 映射 `max_output_tokens -> max_tokens`、`temperature`、`top_p`；当 `text.format.type` 为 `json_schema` 时将紧凑 JSON Schema 注入前置 `system` 提示，并在 `json_schema`/`json_object` 下保证消息含 `JSON` 字样并设置 `response_format={"type":"json_object"}`；未知顶层字段安静忽略。
   - **响应翻译与回封（`translate_deepseek_chat_response_bytes`、`build_responses_sse_from_output`、`build_responses_json_from_output`）**：
     - 将 DeepSeek 返回的 `assistant` 文本内容翻译为 Responses `message` 输出项，将 `tool_calls` 翻译为标准 Responses `function_call` 输出项（支持单轮同时包含文本与多个并行工具调用，并支持思考模型 `reasoning_content` 兜底）；将 `finish_reason="length"/"content_filter"` 准确映射为 `status="incomplete"` 与 `response.incomplete` 事件；为上游 `400`/`402`/`422`/`429` 保留原状态码与脱敏错误摘要。
     - 按客户端 `stream` 标志封装回标准 OpenAI Responses SSE 流（携带单调递增 `sequence_number`，含 `response.output_text.*` 与 `response.function_call_arguments.*` 事件）或 Responses JSON。
2. **OpenAI 原生 `/v1/responses` 透传（`provider_protocol="openai_responses"`）**：
   - 保留客户端 `instructions`、`tools`、`tool_choice` 及其他 Responses 字段（仅按需覆盖 `model`），注入真实 API Key 后直接透传 `/v1/responses` 请求与上游 JSON/SSE 响应，仅做尽力而为的文本摘要与 token 用量审计提取。

## 4. 模式 B 生产接线、默认开启开关与 ECS 最小权限边界

对应实现 `src/application/analysis/production_adapter.py`、`src/application/analysis/live_runtime.py`、`src/application/bot/control/inbound_service.py`、`src/application/inbound/feishu_ws.py`、`src/application/reports/runner.py`、`src/application/service_deploy.py`、`deploy/systemd/options-monitor-report-config-review.service.template` 与 `src/interfaces/cli/analysis_ops.py`：

- **默认开启，支持显式关闭**：`PRODUCTION_ENTRY_ENABLED_DEFAULT = True`；通过 `OM_ANALYSIS_ENABLED=0`、适配器 `enabled=False` 或 CLI `--no-analysis` 均可显式关闭并安全回退（不创建任务目录、不启动代理、不调用 `systemctl`）。
- **宿主机凭据读取（零落盘、零日志暴露）**：`read_host_deepseek_api_key` 主路径直读 `$CREDENTIALS_DIRECTORY/om-llm-deepseek-api-key`（兼容 `runtime-files` 与 `load-credential-encrypted` 两种 systemd 交付模式）；仅 Linux root (`geteuid() == 0`) 下才尝试受控 `/usr/bin/systemd-creds decrypt --name=om-llm-deepseek-api-key /etc/credstore.encrypted/om-llm-deepseek-api-key -`（非 root 直接跳过不可达的 `0700 root:root` 加密库），最后回退显式宿主机环境变量 `DEEPSEEK_API_KEY` / `OM_LLM_API_KEY`。真实密钥仅留在宿主机内存中用于上游转发，绝不写盘、不进沙箱、不进审计或异常文本。
- **统一 `snapshot_sha256` 交接契约**：宿主机在 staging 时将精确 `snapshot_sha256` 同时写入 `/var/lib/om-analysis/mnt/input/runtime.json`（连同 `run_id`、`kind`、`scope`）与同目录 `request.json`，仓内 worker / Codex 无需反推即可产出与回读校验一致的 `om.analysis.result.v1`。
- **私聊 `/prompt` 接线、取消与可中断停机**：
  - 信任私聊直达 `/prompt <问题>` 登记至 `BotHostStore`（`bot_runs`，仅存脱敏身份元数据，零明文问题），封装标准 `om.analysis.request.v1` 调用 Mode B 适配器，将 `om.analysis.result.v1` 渲染为简洁适配手机的中文回复经现有 outbox 送出；
  - 飞书 WebSocket 服务端将 `/prompt` 派发到独立 `om-feishu-ws-analysis-worker` 线程（`retry_outbox=False`，由主 `business_worker` 独占 outbox 轮询消除双线程 SQLite 写锁竞争），确保 ~10s 分析任务绝不阻塞 `/status`、`/positions`、`/help`、`取消分析` 等确定性命令；
  - 为审计落库与清理预留 25s 安全余量（单次私聊沙箱 `wall_timeout_sec <= 155s`，且审计收尾写盘保底 `min_timeout=2.0s`），消除 180s 截止线与 `SQLITE_BUSY` 撞车；
  - 收到 `取消分析` / `停止分析` / `取消当前分析，改为...` 或服务 `SIGTERM` 停机时，`default_systemd_executor`（基于 `Popen` 轮询 `cancel_event`/`cancel_check`）立即中断在途沙箱、触发 `systemctl stop` + `reset-failed`、`proxy.stop()` 与 `/var/lib/om-analysis/jobs/<run_id>` 清场，并通过 `claim_admission_decision` 拦截迟到回复不送达。
- **周报分析接线与硬保护**：支持 `om analysis weekly` 独立执行，以及 `om report run config_review` 完成后自动衔接 `weekly_export` → `ProductionModeBAdapter`，将 AI 产物保存到 `<run_dir>/analysis/weekly_analysis.{json,md}`；合成占位账户 `"default"` 不污染 `real_account_labels`，超 2 账户显式报告 `ACCOUNT_ALIAS_CAPACITY_EXCEEDED` 不静默截断；AI 分析任何失败/超时/缺凭据均**绝不破坏、修改或回滚`config_review` 原始数据产物与成功退出码**。
- **ECS 最小运维权限（阶段一上线前核对项，尚待实机验收）**：
  1. **目录属组与 `UMask=0007`**：部署用户（如 `liuxie`）加入沙箱属组 `gid=988`（`om-analysis`）并**重启**服务加载新补充组；`/var/lib/om-analysis/jobs` 设置 `chown liuxie:988` 与 `chmod 2770`；适配器在 Linux 下保留目录 `S_ISGID` 位并强校验 `st_gid == 988`（不匹配立即 fail-closed 报 `ADAPTER_SANDBOX_GID_MISMATCH`）；已安装的 `om-analysis-modeb@.service` 同步包含 `UMask=0007` 与 `/var/lib/om-analysis/mnt/scratch` `mode=0700,uid=999,gid=988`；
  2. **最小 `sudoers` 授权**（`/etc/sudoers.d/om-analysis`，与既有 `sudo -n systemctl` 惯例一致；非 root Linux 默认调用 `/usr/bin/sudo -n /usr/bin/systemctl`，可通过 `OM_ANALYSIS_NO_SUDO=1` 关闭）：
     - `liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl start --wait om-analysis-modeb@*.service`
     - `liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl stop om-analysis-modeb@*.service`
     - `liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl reset-failed om-analysis-modeb@*.service`
  3. **Systemd 凭据交付（严禁混配 `runtime-files` 与 `LoadCredentialEncrypted=`）**：
     - 确认 `/etc/credstore.encrypted/om-llm-deepseek-api-key` 已加密落盘（`0600 root:root`）；
     - `runtime-files` 模式（如 `options-monitor-report-config-review.service` 与使用 `zzzz-secret-runtime-files.conf` 的 `options-monitor-feishu-ws.service`）：通过 `options-monitor-materialize-service-credentials` 的 `--credential-id om-llm-deepseek-api-key` 物化至 `/run/options-monitor/credentials/<unit>/om-llm-deepseek-api-key`；
     - `load-credential-encrypted` 模式：由 `service_deploy` 在 `bot.enabled=true` 且分析未显式关闭时自动绑定 `LoadCredentialEncrypted=om-llm-deepseek-api-key:/etc/credstore.encrypted/om-llm-deepseek-api-key`（即使旧 `bot.llm.enabled=false` 也不再裁掉）。
- 离线验收测试位于 `tests/test_pr1b1_production_wiring.py` 与 `tests/test_pr2_live_analysis_wiring.py`，全部使用本机回环 mock 上游与注入执行器，不访问公网或阿里云 ECS。

---

## 目标架构：双端统一轻沙箱（待实施）

**以下是设计方向，尚未实施或验收。** 当前部署仍以[现行生产基线](#当前生产实现mode-b-平台支持边界)为准。

### 统一执行方式

两端都计划使用**宿主机本机 Codex + 隔离的 `CODEX_HOME` + 一层平台沙箱**。Linux 将移除专用 squashfs 根镜像（`RootImage`），不再统一打包维护单一固定的 Linux ELF64 产物。各平台改为核对本机 Codex 的可执行路径、架构、版本及参数兼容性。任务只使用专用 Home，不继承个人 Codex 配置、会话或凭据。

- **Linux** 用 systemd 路径白名单限定本机程序、依赖和任务目录，配合 `ProtectSystem=strict`、`ProtectHome=yes`，仅开放必要的写入路径。
- **macOS** 用 `sandbox-exec` 加载 Seatbelt 路径白名单，覆盖同样的程序、依赖和任务目录。

安全边界以 dayu-research 网站执行 Agent 为上限，不额外叠加沙箱。OM 仍按任务交付一份 JSON，保留超时、取消和清场语义。

### 网络、凭据与可复用层

两端计划开放 DNS、HTTP、HTTPS（53、80、443），同时阻断非白名单回环端口，保护 OpenD、PM 和本机控制面。目的地址限制按平台区分。

- **阶段一（Linux ECS）**：宿主机 Codex 安装在 `/usr/local/bin/codex`，取消固定的二进制 SHA-256 锁，启动前校验可执行性和 `codex exec` 必需参数兼容性并缓存结果。用 systemd 的 `IPAddressDeny` 阻断私网及云元数据地址，覆盖 `169.254.0.0/16`（含 `169.254.169.254`）和 `100.64.0.0/10`（含阿里云 `100.100.100.200`）。轻量静态 `nftables` 规则仅针对 UID 999，回环只放行白名单桥接端口，公网出站仅放行 53、80、443。
- **阶段二（macOS）**：`sandbox-exec` 的 Seatbelt 网络规则不支持按具体 IP 或 CIDR 过滤，按协议、端口和 socket 分四步限制出站：默认拒绝，放行必要的 Unix socket 和 53、80、443，拒绝 `localhost:*`，最后仅放行本机任务桥接端口。与 dayu-research 一致，接受这一原生上限，**无法按 CIDR 阻断 RFC1918 局域网**，允许的端口仍可能访问内网服务。

模型请求仍通过宿主机 UDS 代理完成协议转换和鉴权。真实 DeepSeek API Key 仅由宿主机在转发时注入，不进入沙箱。Linux 复用现有宿主凭据读取路径，macOS 将接入[现有 Login Keychain](SECRET_STORAGE.md) 的 `llm.deepseek.api_key`。

共用代码沿用 `contracts.py` 的严格 JSON 和账户检查、`weekly_export.py` 的 `export_weekly_analysis_snapshot` 与事实表聚合、`live_runtime.py` 的私聊和周报编排、`production_baseline.py` 的结果校验，以及 `uds_auth_proxy.py` 的 `UdsAuthProxyServer`、协议转换和凭据回调。

### 残余风险：公网外访与数据外泄

**允许公网外访意味着放弃现行 Mode B 通过内核隔离阻止沙箱直接联网外传数据的保证。** 宿主代理能保护 API Key，但无法约束沙箱另行发出的公网请求。

风险评估须将脱敏后的真实持仓、收益快照视为敏感输入。后续若引入联网检索或外部网页读取，网页中的恶意指令可能通过间接提示注入（prompt injection）诱导工具把快照内容发送到外部站点。落地时须按场景显式评估外泄风险，必要时收紧相关任务的公网访问范围。

### 分步落地与验收（待实施）

1. **阶段一，先精简 Linux。** 保留输入输出契约和宿主代理，将镜像执行器切换为本机 Codex、隔离的 `CODEX_HOME` 和 systemd 薄沙箱。在 ECS 实机重新验证私聊与周报、公网放行、本地服务与内网及云元数据阻断、凭据隔离和任务清理。现有镜像验收结果不覆盖这条新路径。
2. **阶段二，再对齐 macOS。** 在同一执行器抽象下新增 Seatbelt 实现，接通 Login Keychain 和 launchd，补齐安装说明。在 macOS 实机按上述 Seatbelt 边界完成验收后，再更新[部署指南](DEPLOY_LINUX_MAC.md)和[文档索引](INDEX.md)中的平台支持声明。
