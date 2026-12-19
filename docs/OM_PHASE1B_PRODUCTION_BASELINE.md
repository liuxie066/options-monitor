# Phase 1b-0 实机验收基线与 Phase 1b-1 生产接线契约

本文固化阿里云实机已完成验收的 Phase 1b-0 沙箱基线、选项 A（`dayu-research` 方向）宿主机 UDS 认证代理豁免口径、DeepSeek 本地协议 shim 契约，以及 Phase 1b-1 模式 B 生产适配器的默认关闭边界。

## 1. 1b-0 阿里云实机验收基线（已解除阻断）

以下参数已在阿里云 Linux 实机完成验收，作为 Phase 1b-1 生产代码与静态校验的固定真源（对应实现 `src/application/analysis/production_baseline.py`）：

- **固定 Runner 产物**：Codex `0.128.0` Linux `x86_64` musl，SHA-256 `ee37d1c34afdc84d4ede02e7593d968fb70e35f82780920a2fef861bf7c9f1d6`（离线静态校验函数 `src/application/analysis/production_baseline.py::verify_pinned_codex_binary_file` 校验 ELF64 `x86_64` 与 SHA-256，不执行二进制）。
- **固定启动参数**：`--ephemeral --ignore-user-config -c history.persistence="none" -c skills.bundled.enabled=false`，并结合 `--skip-git-repo-check --sandbox read-only --output-schema /schema/result.json --output-last-message /out/result.json [--model <pinned>] -`；业务输入严格经 stdin 传入，禁止经 argv 传递或附加任何越权标志。
- **模式 B systemd 沙箱基线**（渲染与静态校验见 `src/application/analysis/production_baseline.py::render_production_mode_b_service_unit` 与 `src/application/analysis/production_baseline.py::validate_production_mode_b_service_unit`）：
  - 身份与权限：`User=999`、`Group=988`、`NoNewPrivileges=yes`（对应内核 `NoNewPrivs=1`）、`CapabilityBoundingSet=`、`AmbientCapabilities=`、`RestrictNamespaces=yes`、`RestrictSUIDSGID=yes`。
  - 网络隔离：`PrivateNetwork=yes`、`RestrictAddressFamilies=AF_UNIX AF_INET`、`IPAddressDeny=any`、`IPAddressAllow=localhost`，仅通过沙箱内环回适配器桥接至宿主机 UDS `/model.sock`。
  - 系统调用过滤：`SystemCallArchitectures=native`，先声明 `SystemCallFilter=~@network-io @mount @reboot @swap @raw-io @debug io_uring_*`，再仅追加 `SystemCallFilter=socket socketpair bind listen accept accept4 connect getsockname getpeername getsockopt setsockopt sendto recvfrom sendmsg recvmsg shutdown`（两行顺序与清单均严格校验）。
  - 文件系统与进程隔离：只读根与只读 `/input`（`RootDirectory`、`ProtectSystem=strict`、`ProtectHome=yes`、`BindReadOnlyPaths=...:/input`、`BindReadOnlyPaths=...:/model.sock`）、`/out` 挂载在 `/run/...` tmpfs 并为 `/out/tmp` 配置 `TemporaryFileSystem=/out/tmp:rw,nosuid,nodev,noexec,size=...`、`/proc` 启用 `ProtectProc=invisible` 与 `ProcSubset=pid`（即 `hidepid=invisible,subset=pid`）。
  - 生命周期与超时：`RuntimeMaxSec=175s`、`TimeoutStopSec=5s`、`KillMode=control-group`、`KillSignal=SIGTERM`、`SendSIGKILL=yes`、`FinalKillSignal=SIGKILL`、`Restart=no`。

## 2. 选项 A / `dayu-research` 宿主机 UDS 认证代理口径

对应实现 `src/application/analysis/uds_auth_proxy.py`（复用 `src/application/analysis/contracts.py`、`src/application/analysis/egress_guard.py` 及 `src/application/analysis/trial_1b0/` 契约组件）：

- **豁免范围（仅限客户端请求清洗）**：Codex `0.128.0` 客户端在 `POST /v1/responses` 中会强带 4 个内置工具定义；宿主机 UDS 代理在入口接收 `tools`、`tool_choice`、`parallel_tool_calls`，在审计中记录被剥离工具数（`stripped_tool_count`），并**强制覆写转发请求为 `tools=[]`、`tool_choice="none"`**，同时剥离 `parallel_tool_calls`。严禁任何工具定义传给上游模型。
- **上游工具事件零容忍**：继续严格拦截任何上游返回的 `function_call`、`tool_calls`、非 `message` 输出项与非法 SSE 事件；发现即拒绝且不向沙箱释放内容。
- **连接与鉴权边界**：
  - UDS 端通过 `SO_PEERCRED` 校验对端 UID/GID（默认 `999/988`）及可选 cgroup 路径（测试支持注入 `peer_inspector`）。
  - 沙箱仅持有单任务一次性 `dummy` token（常时间比对）；真实上游凭据仅在所有校验通过后由宿主机 `credential_provider` 回调按次注入请求头，绝不进入沙箱、日志、错误响应或审计记录。
- **出域与防 SSRF 约束**：
  - 仅允许 `POST /v1/responses`，严禁 `CONNECT`、非 `POST` 方法、分块请求与越界请求/响应体。
  - 强制校验模型白名单、上游 HTTPS 域名白名单（默认 `api.deepseek.com`、`api.openai.com`）、TLS 1.2+ 证书与主机名校验、DNS 解析结果禁私有/环回/链路本地/保留 IP、禁 `3xx` 重定向、零自动重试、单任务请求次数上限与截止时间。
  - 清洗后的出站请求体与上游返回正文均经过 `src/application/analysis/egress_guard.py::validate_egress_payload` 强校验。

## 3. DeepSeek `POST /v1/responses` ↔ `POST /v1/chat/completions` 本地 shim 契约

在 `src/application/analysis/uds_auth_proxy.py` 中，宿主机代理按上游协议区分两种受控模式：

1. **DeepSeek `/v1/chat/completions` 本地 shim（`provider_protocol="deepseek_chat_completions"`）**：
   - 请求翻译（`translate_responses_to_deepseek_chat`）：将 `instructions` 映射为 `system` 消息，将字符串或纯文本消息列表 `input` 映射为 `messages`（`developer` 映射为 `system`，拒绝含工具调用或非文本分片的条目），映射 `max_output_tokens -> max_tokens`，强制 `tools=[]`、`tool_choice="none"`、`stream=false`，并在请求声明结构化 JSON 输出时设置 `response_format={"type":"json_object"}`；翻译后再次通过 `egress_guard` 校验。
   - 响应强校验（`validate_deepseek_chat_response_bytes`）：严格 JSON 解析，仅接受单条 `finish_reason="stop"` 的 `assistant` 文本响应；拒绝任何 `tool_calls` / `function_call`；在宿主机执行 `egress_guard` 与 `om.analysis.result.v1` JSON Schema 强校验。
   - 协议回封：校验全部通过后，按客户端 `stream` 标志封装回标准 OpenAI Responses SSE 流（`build_responses_sse_from_text`）或 Responses JSON（`build_responses_json_from_text`）。
2. **OpenAI 原生 `/v1/responses` 透传（`provider_protocol="openai_responses"`）**：
   - 同样强制清洗 `tools=[]`、`tool_choice="none"` 与 `egress_guard` 校验；流式响应逐帧缓冲验证 SSE（拒绝 `function_call`、坏帧、越界与缺终结事件），校验全部通过（含 `om.analysis.result.v1` Schema）后才一次性释放给沙箱。

## 4. 模式 B 单任务生产适配器与默认关闭边界

对应实现 `src/application/analysis/production_adapter.py`：

- 完成单任务输入装填（只读 `request.json` 与 `result.schema.json`）、一次性 `dummy` token 与 UDS 代理生命周期绑定、systemd 模式 B 单元执行接口、`/out/result.json` 防符号链接安全读取与 `om.analysis.result.v1` 校验、代理审计摘要互证、结构化审计输出以及超时/异常确定性清场。
- **真实生产入口默认关闭**：`PRODUCTION_ENTRY_ENABLED_DEFAULT = False`；未显式启用时 `run_single_task` 直接返回 `PRODUCTION_ENTRY_DISABLED`，不创建任务目录、不启动代理、不调用 `systemctl`。本阶段不接入现有监控扫描、通知、报告或 IM 业务热路径。
- 离线验收测试位于 `tests/test_pr1b1_production_wiring.py`，全部使用本机回环 mock 上游与注入执行器，不访问公网或阿里云 ECS。
