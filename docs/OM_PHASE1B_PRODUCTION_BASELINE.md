# Phase 1b-0 实机验收基线与 Phase 1b-1 生产接线契约

本文固化阿里云实机已完成验收的 Phase 1b-0 沙箱基线、宿主机 UDS 协议转换与凭据注入代理契约（OpenAI `/v1/responses` ↔ DeepSeek `/v1/chat/completions`），以及 `src/application/analysis/` 精简生产核心（安全边界以 `dayu-research` 为上限，已移除 `trial_1b0/` 试验件、离线模拟层、`egress_guard` 与 `scope_manifest` 官僚层）：

- `src/application/analysis/contracts.py`：严格 JSON 解码、UTC 规范化与轻量实名账户字面量防泄露检查（`reject_forbidden_literals`）。
- `src/application/analysis/weekly_export.py`：单账户周报数据导出与事实表构建（直接校验 `run.json`/`report.json`/`candidate_evidence.json` 并按账户/市场隔离快照）。
- `src/application/analysis/production_baseline.py`：Mode B systemd 模板渲染与静态校验、Codex `0.128.0` 参数校验及 `om.analysis.result.v1` 输出校验。
- `src/application/analysis/uds_auth_proxy.py`：宿主机 UDS 协议转换（OpenAI Responses ↔ DeepSeek Chat Completions）与 API Key 注入。
- `src/application/analysis/production_adapter.py`：Mode B 单任务宿主机执行器（默认开启，支持显式关闭回退安全拒绝）。
- `src/application/analysis/live_runtime.py`：宿主机 DeepSeek 凭据读取（零落盘）、私聊 `/prompt` 适配与周报 AI 分析编排。

## 1. 1b-0 阿里云实机验收基线（已解除阻断）

以下参数已在阿里云 Linux 实机完成验收，作为 Phase 1b-1 生产代码与静态校验的固定真源（对应实现 `src/application/analysis/production_baseline.py`）：

- **固定 Runner 产物**：Codex `0.128.0` Linux `x86_64` musl，SHA-256 `ee37d1c34afdc84d4ede02e7593d968fb70e35f82780920a2fef861bf7c9f1d6`（离线静态校验函数 `src/application/analysis/production_baseline.py::verify_pinned_codex_binary_file` 校验 ELF64 `x86_64` 与 SHA-256，不执行二进制）。
- **固定启动参数**：`--ephemeral --ignore-user-config -c history.persistence="none" -c skills.bundled.enabled=false`，并结合 `--skip-git-repo-check --sandbox read-only --output-schema /schema/result.json --output-last-message /out/result.json [--model <pinned>] -`；业务输入严格经 stdin 传入，禁止经 argv 传递或附加任何越权标志。
- **模式 B systemd 沙箱基线**（渲染与静态校验见 `src/application/analysis/production_baseline.py::render_production_mode_b_service_unit` 与 `src/application/analysis/production_baseline.py::validate_production_mode_b_service_unit`）：
  - 模板名：默认 `om-analysis-modeb@%i.service`（支持通过 `unit_template` 配置 `om-analysis*@%i.service`，避免与模式 A `om-analysis@%i.service` 冲突）。
  - 身份与权限：`User=999`、`Group=988`、`UMask=0007`（确保沙箱在 `/out` 写出的 `result.json` 与临时子目录对同组 `gid=988` 可读可写，供非 root 宿主机用户读取与清场）、`NoNewPrivileges=yes`（对应内核 `NoNewPrivs=1`）、`CapabilityBoundingSet=`、`AmbientCapabilities=`、`RestrictNamespaces=yes`、`RestrictSUIDSGID=yes`。
  - 网络隔离：`PrivateNetwork=yes`、`RestrictAddressFamilies=AF_UNIX AF_INET`、`IPAddressDeny=any`、`IPAddressAllow=localhost`，仅通过沙箱内环回适配器桥接至宿主机 UDS `/proxy/model.sock`。
  - 系统调用过滤：`SystemCallArchitectures=native`，先声明 `SystemCallFilter=~@network-io @mount @reboot @swap @raw-io @debug io_uring_setup io_uring_enter io_uring_register`（Ubuntu 24.04 systemd 255.4 会静默忽略通配符 `io_uring_*`，静态校验显式拒绝 `io_uring_*` 防回退），再仅追加 `SystemCallFilter=socket socketpair bind listen accept accept4 connect getsockname getpeername getsockopt setsockopt sendto recvfrom sendmsg recvmsg shutdown`（两行顺序与清单均严格校验）。
  - 文件系统与进程隔离：默认使用只读 squashfs 镜像 `RootImage=/var/lib/om-analysis/worker.squashfs` + `RootImageOptions=root:ro`（同时保留可选 `RootDirectory` 兼容路径，二选一互斥）；`ProtectSystem=strict`、`ProtectHome=yes`；`jobs_host_root` 默认 `/var/lib/om-analysis/jobs`（同时支持 `/run/...`）；只读绑定 `BindReadOnlyPaths=<jobs_root>/%i/input:/input`，可写绑定 `BindPaths=<jobs_root>/%i/out:/out`，以及目录级 UDS 代理绑定 `BindPaths=<jobs_root>/%i/proxy:/proxy:norbind`（宿主机 `proxy/` 目录权限 `0o550`、`model.sock` 权限 `0o660`，避免 Linux VFS 下单文件只读绑定导致 `connect(AF_UNIX)` 报 `EROFS`，同时保持沙箱对 `/proxy` 目录无写权限）；为 `/out/tmp` 配置 `TemporaryFileSystem=/out/tmp:rw,nosuid,nodev,noexec,mode=0700,uid=999,gid=988,size=...`（按沙箱 UID/GID 显式指定挂载属主与权限）；`/proc` 启用 `ProtectProc=invisible` 与 `ProcSubset=pid`（即 `hidepid=invisible,subset=pid`）。
  - 入口与生命周期：`ExecStart` 默认对齐只读镜像内入口脚本 `/entry.sh`（支持配置只读根内受限绝对路径，禁止指向 `/out`、`/tmp` 等可写路径），可选带标准 Mode B 参数指向 `--socket /proxy/model.sock` 或直接执行受限入口脚本；`RuntimeMaxSec=175s`、`TimeoutStopSec=5s`、`KillMode=control-group`、`KillSignal=SIGTERM`、`SendSIGKILL=yes`、`FinalKillSignal=SIGKILL`、`Restart=no`。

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
- **统一 `snapshot_sha256` 交接契约**：宿主机在 staging 时将精确 `snapshot_sha256` 同时写入 `/input/runtime.json`（连同 `run_id`、`kind`、`scope`）与 `/input/request.json`，沙箱 `/entry.sh` / Codex 无需反推即可产出与回读校验一致的 `om.analysis.result.v1`。
- **私聊 `/prompt` 接线、取消与可中断停机**：
  - 信任私聊直达 `/prompt <问题>` 登记至 `BotHostStore`（`bot_runs`，仅存脱敏身份元数据，零明文问题），封装标准 `om.analysis.request.v1` 调用 Mode B 适配器，将 `om.analysis.result.v1` 渲染为简洁适配手机的中文回复经现有 outbox 送出；
  - 飞书 WebSocket 服务端将 `/prompt` 派发到独立 `om-feishu-ws-analysis-worker` 线程（`retry_outbox=False`，由主 `business_worker` 独占 outbox 轮询消除双线程 SQLite 写锁竞争），确保 ~10s 分析任务绝不阻塞 `/status`、`/positions`、`/help`、`取消分析` 等确定性命令；
  - 为审计落库与清理预留 25s 安全余量（单次私聊沙箱 `wall_timeout_sec <= 155s`，且审计收尾写盘保底 `min_timeout=2.0s`），消除 180s 截止线与 `SQLITE_BUSY` 撞车；
  - 收到 `取消分析` / `停止分析` / `取消当前分析，改为...` 或服务 `SIGTERM` 停机时，`default_systemd_executor`（基于 `Popen` 轮询 `cancel_event`/`cancel_check`）立即中断在途沙箱、触发 `systemctl stop` + `reset-failed`、`proxy.stop()` 与 `/var/lib/om-analysis/jobs/<run_id>` 清场，并通过 `claim_admission_decision` 拦截迟到回复不送达。
- **周报分析接线与硬保护**：支持 `om analysis weekly` 独立执行，以及 `om report run config_review` 完成后自动衔接 `weekly_export` → `ProductionModeBAdapter`，将 AI 产物保存到 `<run_dir>/analysis/weekly_analysis.{json,md}`；合成占位账户 `"default"` 不污染 `real_account_labels`，超 2 账户显式报告 `ACCOUNT_ALIAS_CAPACITY_EXCEEDED` 不静默截断；AI 分析任何失败/超时/缺凭据均**绝不破坏、修改或回滚原确定性 `config_review` 周报主产物与成功退出码**。
- **ECS 最小运维权限（上线 `v4.6.106` 核对项）**：
  1. **目录属组与 `UMask=0007`**：部署用户（如 `liuxie`）加入沙箱属组 `gid=988`（`om-analysis`）并**重启**服务加载新补充组；`/var/lib/om-analysis/jobs` 设置 `chown liuxie:988` 与 `chmod 2770`；适配器在 Linux 下保留目录 `S_ISGID` 位并强校验 `st_gid == 988`（不匹配立即 fail-closed 报 `ADAPTER_SANDBOX_GID_MISMATCH`）；已安装的 `om-analysis-modeb@.service` 同步包含 `UMask=0007` 与 `/out/tmp` `mode=0700,uid=999,gid=988`；
  2. **最小 `sudoers` 授权**（`/etc/sudoers.d/om-analysis`，与既有 `sudo -n systemctl` 惯例一致；非 root Linux 默认调用 `/usr/bin/sudo -n /usr/bin/systemctl`，可通过 `OM_ANALYSIS_NO_SUDO=1` 关闭）：
     - `liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl start --wait om-analysis-modeb@*.service`
     - `liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl stop om-analysis-modeb@*.service`
     - `liuxie ALL=(root) NOPASSWD: /usr/bin/systemctl reset-failed om-analysis-modeb@*.service`
  3. **Systemd 凭据交付（严禁混配 `runtime-files` 与 `LoadCredentialEncrypted=`）**：
     - 确认 `/etc/credstore.encrypted/om-llm-deepseek-api-key` 已加密落盘（`0600 root:root`）；
     - `runtime-files` 模式（如 `options-monitor-report-config-review.service` 与使用 `zzzz-secret-runtime-files.conf` 的 `options-monitor-feishu-ws.service`）：通过 `options-monitor-materialize-service-credentials` 的 `--credential-id om-llm-deepseek-api-key` 物化至 `/run/options-monitor/credentials/<unit>/om-llm-deepseek-api-key`；
     - `load-credential-encrypted` 模式：由 `service_deploy` 在 `bot.enabled=true` 且分析未显式关闭时自动绑定 `LoadCredentialEncrypted=om-llm-deepseek-api-key:/etc/credstore.encrypted/om-llm-deepseek-api-key`（即使旧 `bot.llm.enabled=false` 也不再裁掉）。
- 离线验收测试位于 `tests/test_pr1b1_production_wiring.py` 与 `tests/test_pr2_live_analysis_wiring.py`，全部使用本机回环 mock 上游与注入执行器，不访问公网或阿里云 ECS。
