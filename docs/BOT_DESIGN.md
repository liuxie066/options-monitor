# Bot / Python runtime / Scene v7

> **历史设计档案（适用范围说明）**：通用 Bot 进程内模型对话入口（`om_chat` Scene、`om bot run` / `eval`、`om bot migrate`）及旧自研 Harness 壳/工具/场景/记忆/迁移模块均已退役，原 `group-query-bot` 插件亦已退役（`src/application/bot/runtime.py::request_model` 当前在 `src/` 中无活跃生产调用方）。本文仅「原消息重放与待发回复权限」与「保留边界」中的历史数据留存原则仍具现行参考价值，其余章节保留为历史设计档案；**全项目唯一的架构分层、模块归属、现行入口与 R2.3 Bot 退役路线统一见 [ARCHITECTURE.md](ARCHITECTURE.md#3-外部入口原生-cli入站通道与-bot-遗留演进)**，另见 [OM_AGENT_CAPABILITY_MAP.md](OM_AGENT_CAPABILITY_MAP.md)、[INBOUND_CONTROL.md](INBOUND_CONTROL.md) 与 [Phase 1b 生产基线](OM_PHASE1B_PRODUCTION_BASELINE.md)。

当前组合入口：外部 CLI Tool Gateway（`./om tools`、`./om-agent`）已退役，外部调用统一使用原生 `./om` CLI（见 [`SKILL.md`](../SKILL.md)）；内置 Bot 私有内部工具注册表（`src/application/agent_tool_registry.py`）共 45 个内部工具、30 个纯读工具，组合工具仅保留 `portfolio_assignment_scenario` 和 `portfolio_greeks_stress`。`portfolio_query`、`portfolio_pnl_bridge`、`portfolio_cash_bridge` 已正式退役，Bot Control 与诊断清单同样不暴露这些入口。下文 29 工具 Scene 与模型发现机制是历史设计，不代表当前可用能力。


Bot 支持解释 OM 策略、分析已记录的报错、说明历史过滤原因和查询当前卖出开仓候选，并提供连续对话、个人记忆和只读工具调用。本文描述开发中的源码合同；是否已发布、是否部署以及真实模型的效果需要分别验证。

## 调用链

Control 的真人查询回复使用业务名称与中文状态，保留账本口径、分页范围、扫描结果与通知确认数量；
不展示数据库表名或内部汇总责任名称。日志等明确的排障查询仍保留诊断信息，工具 JSON 不随文案变更。

渠道鉴权与去重 → `channel_facade.py` → `local_harness.py` → `host.py` → `runtime.py`。

`runtime.py` 直接使用现有 Python Chat Completions / Responses 适配器。没有历史上下文的首轮默认使用原生 `tool_choice=required` 要求一次工具调用；Host 对独立数字+P/C 简写或完整 put/call 词片段（如“腾讯put”“NVDA call”“卖put”）显式允许先澄清；明确的解释、过滤原因和报错查询仍优先读取，工具名单本身不改变默认值。已有上下文的追问由模型判断是否需要重读。Host 校验参数和固定范围，调用原有 OM 工具，返回脱敏结果；模型随后直接给出正文。没有 Pi 子进程、IPC、答案提交工具、claims 或证据编号准入。

工具由现有 registry 与各领域 `TOOLS` 定义；历史 Scene 曾按已移除：`src/application/bot/om_chat.scene.json` 的 `tool_selection.names` 投影 29 个业务只读工具，覆盖项目、诊断、报告、标的解析及组合读取。`position_advice_read` 不在本次清单内，`preview_notification` 和 `portfolio_cash_bridge` 仍退役。`option_positions_read` 保留原有 `action=events` 投影。渠道场景按身份追加 `bot_memory`，Control 仍按既有条件追加预览工具。工具继续拥有账户、配置、历史快照、分页和真实状态判断；Bot 不重新计算历史筛选结果。

## 工具发现模式

Host 从进程环境读取 `OM_BOT_TOOL_DISCOVERY=full|index`，省略时为 `index`；其他值返回 `CONFIG_ERROR`。默认从 full 改为 index，减少首轮及后续请求携带的 schema；显式设置 `OM_BOT_TOOL_DISCOVERY=full` 可直接下发完整定义。两种模式共用上述 29 个业务工具及同一 allowlist。

- `full`：每次正常模型请求直接携带 29 个业务工具的完整 Bot schema。
- `index`：初始只提供业务工具的名称/用途索引，以及私有 `find_tools(query)`、`get_tool_schema(name)` 定义。`find_tools` 用本地关键词、中文双字片段与别名匹配，最多返回 3 个工具的用途和参数摘要。命中后，完整 Bot schema 从下一次模型请求起下发并允许调用；同批中的业务调用仍被拒绝。已知精确名称可用 `get_tool_schema` 返回完整定义并激活。

发现状态仅存在于单次 run，后续 run 重新检索；已激活 schema 在该 run 后续正常请求中保留。`bot_memory` 和 Control 预览工具按原条件常驻，不通过业务检索授予权限。最后答复阶段仍会移除所有工具。

连续两次检索未命中时返回可恢复的 `NEEDS_NARROWING`，提示换关键词或从索引选择精确名称。调用未下发的名字返回可恢复 `INPUT_ERROR`，提示先检索并等下一次请求；未知、退役及写工具不能靠发现激活。index 模式的元工具、拒绝、参数解析失败和预算拒绝均经过 Host 的 `tool_call`/`tool_result` 审计与标准 result envelope；目录结果不作为个人经验记忆的业务证据。检索调用计入现有工具预算，失败批次、模型轮数、deadline、取消和上下文容量限制继续生效。没有向量库、额外网络检索或新业务执行入口。

新增读取使用原 `build_tool_payload` → `call_read_tool` → `execute_tool` 路径。简报、平仓报告和质量状态要求明确授权账户并绑定所选市场；平仓报告不接受跨市场 `market_scope=all`。质量工具的范围投影只保留账户/市场可证明匹配的 datasets、运行检查和 incidents，移除整份产物的扩展事实，并按所选结果重新汇总；没有匹配运行证据时状态为 `unknown`。组合工具校验复数 `accounts`，禁止缺省聚合和全局账户目录，且只接受与底层客户端相同的可信 US 配置路径。账户发现使用 `project_context`。这些限制在 full/index 下相同。

`option_performance_report` 保持原有账户级跨市场计算，`config_key` 仅选择配置。Bot 要求 US/HK 双市场读取授权，并验证选中账户在两份身份和新鲜度有效的配置中均获准；省略账户时验证所选配置的全部账户。单市场授权下返回明确错误。`symbol_config_read` 在授权之前使用原有符号校准器解析配置别名，核实实际目标配置，再将已核实的规范代码传给原工具。

29 个 schema 会增加 full 的输入。实际模型配置仍由操作者提供，Host 不自动提高 `context_window_tokens`；容量不足返回 `context_capacity`，可使用 index 或显式配置更大窗口。离线评测夹具使用 64k，另有 24k 的 index 成功与 full 容量拒绝测试。token 代理收益不等于真实账单、缓存命中率或真实模型的检索准确率。

## 指定标的卖出开仓候选

`option_candidates` 接受 1–5 项标准 `queries`；参数、结果和业务边界见
[工具合同](TOOL_REFERENCE.md#指定标的卖出开仓候选)。它查询当前合约，Bot 不复制筛选或排名。
`short put` / “卖 put”对应 `short_put`，`short call` / “卖 call”对应 `short_call`。
用户指定 Delta 上限时传 `max_abs_delta`，两种方向均比较绝对值；明确同时查询两种卖出方向时
生成两项，复用同一标的与上限。结果直接展示 Delta 和实际阈值；`data_quality` 标注休市参考时，
保留行情参考日期、正股源时间与本次评估时间，不能称为实时可成交报价。
独立的 `370P/370p`、`230C/230c`、`230.5c` 只表示行权价和期权类型；只有用户当前表达或
明确适用于本查询的上下文包含卖出动作，才生成卖出开仓参数。没有方向先问买入还是卖出，
不调用工具；买入、平仓、否定、类型/行权价冲突和标的对应不明需说明限制或澄清。
不从完整合约代码或更长标识截取简写，不从助手建议推定方向，不补造到期日或展开笛卡尔积。

Host 的窄简写检测只放开首轮澄清，不解析方向或生成工具参数；普通策略/报错问题仍要求首轮读取。
对话语义由 scene 提示和模型处理，脚本模型用例证明允许零调用澄清及标准 JSON 接入，
不代表对任意自然语言的确定性意图拦截或真实模型效果。

`build_tool_payload` 对该工具只构造公共参数，不套用旧单市场路由。
Host 把 `manifest.fixed_tool_input` 单独传给 `call_read_tool(trusted_input=...)`；
该边界复核 `read_generation/read_markets`，用应用 `normalize_queries` 规范化整批，并校验配置身份。
任一市场越权、身份冲突或可信上下文缺失，整次返回 `PERMISSION_DENIED`，不执行允许部分。
配置缺失/过期仍绑定明确路径，由应用返回对应项 unavailable，不改用其他市场。
可信配置以小写市场到配置路径的映射、固定 `runtime_root`、deadline 和 cancelled，经
`option_candidates_context` 传入执行层；模型不能填写这些值。CLI 直接执行工具不要求 Bot 授权上下文。

`observation.host_scope` 对该工具记录已验证的 `markets` 数组，旧工具继续使用单个 market/account。
共享 `read_execution.bounded_call/check_run/RunStopped` 保留 Bot runtime 兼容导入，
worker 显式复制 ContextVar；应用在自身预算内保留已完成结果，超时不等于远端 SDK 已取消。

## 上下文与记忆

同一渠道、用户、会话和配置范围的最近 10 轮用户/助手正文存入 Host SQLite，和回答及回复 outbox 在同一事务中保存。工具结果用于当前分析；历史回答只提供连续性，当前业务事实必须重读。上下文过长时压缩较旧完整消息组，保留当前问题和最近工具配对；删去的正文只留下标为不完整的短摘录。首次模型请求后优先使用 provider 返回的输入 token 数校准本地估算，再判断是否压缩；provider 不返回 usage 时才使用保守估算提前收束。

个人记忆复用既有 `BotMemoryStore`，按鉴权用户与配置范围隔离。支持明确请求后的保存、查看、搜索、纠正、删除，保留原始用户引用、修订校验、幂等与读取确认。当前不运行后台自动记忆整理。旧 Pi 会话数据库保留，但不作为新版上下文读取来源。

## 完成与失败

默认最多 16 次模型调用、12 次工具调用，总计 180 秒，预留 45 秒回答。工具额度耗尽或连续失败批次达到场景限额（默认 3 批）后关闭工具，要求模型说明已知结果和缺口。一次模型响应中的非空工具批次全部失败才累计一次；其中任一结果成功则重置连续失败批次，但不会重新开启已因独立额度或结束条件关闭的工具。正文达到输出上限最多续写一次；取得工具结果后遇到模型异常，预算允许时尝试一次最终回答。

未知工具、非法参数和跨范围参数不能执行。工具失败保持失败，过大的结果要求缩小范围，不当作有效空结果。项目源码一次最多读取 300 行；读取 cursor 自带下一位置，后续请求无需重复 start_line。模型观察不包含配置或内容摘要 hash，避免把完整性元数据误当业务原因；Host 和工具 owner 仍保留这些校验。取消或超时后的模型/读取结果不能保存答案；已运行的读取线程可能持续到自身超时，但没有提交回答的权限。

运行诊断保留 `ran_scan` 的扫描尝试语义；`usable_scan_result` 仅由同运行、账户和市场的完整校验封存证据决定：至少一个范围完成为 true（包括零候选及部分成功），已验证但没有完成范围为 false，仅有指标记录时为 null。Bot 不从扫描尝试或预期范围推断结果可用。指标诊断行补充封存结果时，以 `usable_scan_result_source=validated_candidate_bundle` 标明该字段来源；它不改变指标原因、时间或记录间的因果关系。

`runtime_runs` 的封存运行汇总会读取同次 `account_metrics`，校验运行、账户、市场及封存 manifest 的账户配置哈希后，将指标原值补入 `outcomes.pipeline_completed_successfully`。`account_execution` 分别保留该账户执行记录的时间、允许公开的原因和 `source_kind=account_metrics`；其内容摘要由读取 owner 保留，Bot 观察移除。缺少 metrics 时账户执行结果保持 null；已存在但冲突或损坏的 metrics 不作为可信运行汇总返回。账户失败不改变候选快照的封存时间、修订、扫描范围或结果可用性；`causal_link_to_other_records=not_established` 不把两条记录解释为因果链。`account_metrics` 与 `run_audit` 同样是独立记录；除非单条记录明确给出关系，运行 ID、顺序和时间接近均不构成因果链。

完整校验为 `no_applicable_scope` 的封存运行没有策略市场条目。`runtime_runs` 读取这类记录时，须以同次 `account_metrics` 核对 run、账户、请求市场及 manifest 的账户配置哈希；依据缺失、冲突或封存损坏时仍拒绝。匹配记录可列举及按 ID 读取，但保留 `scanned=false`、`usable_scan_result=false`，因此不会进入 `scanned_only` 结果。候选资源仍须通过完整封存校验，原始 metrics 与配置内容不作为候选资源暴露。

### 成交回执的市场参数纠错（本次实现设计）

问题：渠道会话固定 `config.us.json`，用户给出美股期权成交 `deal_id`，没有指定市场；模型却向 `receipt_read` 传入 `market=HK`。工具正确返回 `SCOPE_DENIED`，模型随后把参数冲突说成“这笔回执属于 HK”，并建议切换配置。`SCOPE_DENIED` 只证明请求参数超出当前授权范围，不能证明回执的实际市场或是否已被监听。通知里的“香港”也可能是时间地点或券商地点，不能据此填写 `market`。模型把完整 `deal_id` 写成省略形式同样会破坏精确查询。

本次只修 Bot 的只读查询路径，保持渠道固定配置、`receipt_read` 自身的账户和市场权限校验、源数据与成交入账流程不变。

1. Host 在 `build_tool_payload` 构造 `receipt_read` 参数时，以固定 `config_key` / `config_path` 对应的可信运行配置推导市场。模型显式传入的 `market` 与可信市场不同（大小写不计），则在调用工具前返回 `INPUT_ERROR`：指出冲突来自**本次工具参数**、成交实际市场仍未知；若用户没有明确指定市场，模型应省略 `market` 并按当前固定范围重试。不得自动改为模型要求的市场，也不得把冲突包装成“资源属于 HK”。工具自身的 `SCOPE_DENIED` 保持最后防线。
2. 对 `receipt_read` 的 `deal_id`，Host 拒绝包含 `...` 或 `…` 的省略形式；提示使用用户给出的完整原值。其他合法标识不强加数字长度约束。模型提示词明确区分时区/券商所在地与标的市场，保留用户输入中的完整 ID；精确 ID 查询失败后不得省略 ID 退化为列表查询，再把某一行当成目标成交。若当前问题和可信上下文只有遮盖后的 ID，应请用户提供完整值，不从回执观察中的遮盖值还原。
3. 用户明确要求查询当前固定范围之外的市场时，模型应只报告当前会话无法核实该市场，不能切换授权、跨范围查询，也不能声称目标回执属于那个市场。Host 的硬保证是不会执行**参数显式指定**的跨范围回执查询；目前 `build_tool_payload` 不接收原始用户问题，因此仅靠此层无法禁止模型在明确跨范围请求后省略 `market`、读取当前范围。提示词约束此类重试，脚本测试检查该行为，但不能据此声称 Host 已建立用户意图级的硬拦截。无可信市场或配置不可读时，保持失败，不默认为 US。

验收：用真实 Host 工具循环的隔离 fixture 覆盖“US 固定范围 + 模型误传 HK → `INPUT_ERROR` 且实际读取次数为零 → 省略市场并保留完整 ID 重试 → 返回 US 回执”；覆盖同范围大小写、显式跨范围工具参数和省略 `deal_id` 时的零读取、完整 ID 可读。用脚本模型检查明确的用户跨范围请求不会省略 `market` 去读当前范围、只有遮盖 ID 时请求补全，且错误观察与回答不把参数冲突推断成回执市场。真实模型措辞效果需单独实测，脚本模型测试只证明 Host 合同与提示词输入及指定脚本行为。

复用归属：可信市场推导复用 `runtime_config_freshness.infer_runtime_config_market` 与 `agent_tool_config.load_runtime_config`；参数汇合和报错复用 `bot.tools.build_tool_payload`、`host.py` 的 `INPUT_ERROR` 观察；数据与权限复用 `agent_tools.receipts._receipt_read`；提示词更新 `bot/prompts/tool_rules.md`。不新增市场字段、状态、权限或查询工具。检索范围为上述 owner、`bot/scene.py`、`bot/channel_facade.py` 及相关 Bot/回执测试；关键词为 `receipt_read`、`market`、`deal_id`、`SCOPE_DENIED`、`build_tool_payload`。这些位置已有所需 owner，无新增领域结构。

## 跨市场只读查询设计（2026-09-29）

目标：经渠道 sender allowlist 鉴权的 Bot 用户，在显式配置的只读市场集合内查询 US/HK；例如「3690.HK 的被指派」可选择 HK，并分别查询本地期权交易事件与成交归属记录。保留每次读取的市场、账户和证据来源。此处是源码设计，生产配置和服务变更另行授权。

非目标：不改 Control、交易/账本写入、通知、券商连接，也不把行情或标的代码当成真实指派证明。不让模型决定授权。旧单市场配置默认维持单市场。

现状与依据：渠道入口只接受一个 `config_key` 或 `config_path`，`resolve_trusted_config_scope` 校验身份和新鲜度；Scene 将主配置作为 Host 的可信输入，普通工具按请求选择获准市场，候选批量按各项标的确定市场集合。`bot.default_market_scope=all` 仅是 Control 默认市场语义，不是 Bot 读权限。现有 `receipt_read` 有 market 字段，`trade_attribution_read` 和 `option_positions_read` 有 config_key；后者在 Scene 中仅开放 events 查询。`symbol_market` 已提供标的身份判断。个人记忆当前以 sender 和单配置权限隔离，旧会话不能在授权扩张或撤销后直接继承。

选择的合同：

1. 在经验证的独立 `config.bot.json` 的 `bot` 中增加显式 `read_markets: [us, hk]`；缺省为渠道原有单市场。只接受无重复的 `us`/`hk` 非空列表，必须包含渠道主市场；列表形状非法时配置验证失败，遗漏主市场时该渠道请求无法启动。主市场快照提供市场和账户身份，不提供读权限。渠道从同一运行目录解析另一个标准市场文件，不接受模型路径；每次选中后核验文件身份、新鲜度、账户集合及其与实际数据 runtime root 的对应关系。当前 allowlist 用户可配置双市场，生产启用仍遵守配置变更授权。
2. 渠道把市场集合和 Bot 配置代际传入 Host 的可信合同。Host 根据顶层 `config_key`/`market`/`symbol` 和嵌套 `query.symbol` 选择目标市场并拒绝冲突；各工具 owner 规范化筛选并校验 cursor 绑定的查询条件。`symbol_market` 的大写值转为小写比较。省略时单市场沿用原行为，双市场且无可判定标的的查询要求明确市场，不能默选 US。Host 只为选中市场注入可信配置，工具 owner 仍作最终验证；模型永远不能传 `config_path`。
3. Host 对目标市场及顶层/嵌套账户一起校验；同名 `lx` 只有在该市场配置包含 `lx` 时可读。成功构造工具 payload 后产生的工具观察附独立的 Host 路由标签（实际 market/account/tool）；输入被 Host 拒绝时没有这类标签。保留工具自身来源，不能把 Host 标签写成券商证明。回答说明本地 ledger、归属记录还是回执及分页覆盖；空、缺失、失败和未授权各自明确。普通工具每次只读一个市场；`option_candidates` 的批量授权按上文单独处理，不合并不同查询的事实。账户级绩效报告须完整双市场授权，`config_key` 不表示报告只含该市场。
4. Scene 加入已有 `option_positions_read` 的 `events` 查询，限制可见字段为只读必要筛选；暂不开放 `list`，因为它的共享账本读取尚无市场谓词。现有事件投影补 `event_type`，据此区分本地 assignment 与普通 close，不把它称为券商确认。`trade_attribution_read` 保留独立入口并在现有 owner 增加规范化 `symbol` 筛选，分页前过滤。用户说「被指派」时按 HK 标的定位并分别核验可用证据；缺账户时仅在可信 HK 配置有唯一账户时可默认，否则请用户给账户。未读尽分页只能报告已查页，不能作否定结论。旧 `receipt_read` 的完整 ID 和不降级广泛查询规则继续适用。
5. 会话键和个人记忆 owner 绑定渠道、sender、conversation、主配置身份与 Bot 配置代际；取消分析先按当前会话键定位，再按可信渠道身份匹配并取消旧代际的活跃运行。代际取已校验 assistant 文件的规范路径、完整字节 SHA-256、`_generated.generated_at` 及文件 `mtime_ns`；受控构建的 A→B→A 得到新代际。渠道只从可信 assistant 路径生成并写入合同，`session_key_for_contract` 和 `scope_from_contract` 从同一路径重算并比对，不能信任模型或序列化字段。业务证据记忆在现有 `account_scope` 使用 `us:lx`/`hk:lx`，只从工具的可信实际市场和账户生成。每次重建 Bot 配置（包括版本升级）都会隔离旧会话和个人记忆，即使 `read_markets` 未变；旧数据保留但不自动迁移。每次工具读取前以及回答/outbox 持久化前复核代际，变化即中止本轮，不返回旧授权下的结果。不可读取的配置、冲突、撤权和工具异常均失败关闭，不以空结果返回。

| Scene 工具 | 模型可选市场 | Host 行为 |
| --- | --- | --- |
| `receipt_read` | `market`，双市场 cursor 续页仍必填 | 可信目标配置与回执根目录一致，显式冲突拒绝 |
| `option_positions_read.events`、`trade_attribution_read` | `config_key`；有 `symbol` 时可由标的推导，双市场 cursor 续页仍必填 | 只注入目标市场配置；账户和标的按目标核验 |
| `project_context`、`candidate_filter_explain`、`runtime_status` | 已有 `config_key`；候选工具也可由 `symbol` 推导 | 只注入目标市场配置；无市场且双市场时要求澄清 |
| `runtime_runs`、`runtime_logs` | 在现有 Bot 可见 schema 增加已有 `config_key` 字段 | 只注入目标市场配置；无市场且双市场时要求澄清 |
| `project_files` | `resource=project` 不表示市场；`resource=run` 使用已有 `config_key` | 项目源码不作为市场事实；运行证据按目标市场核验 |

所有显式字段须在一次调用内一致。双市场 cursor 不单独作为授权或市场选择器，续页重复原 `market`/`config_key`；原工具的 cursor 签名和筛选校验仍有效。Host 的路由标签与工具自身来源分列，未注入目标配置的工具不得声明目标市场事实。

有可信读取代际时，模型上下文将渠道主配置显示为 `reference.channel_config_key`，避免把渠道 US 误认成固定查询市场；Host 内部的 `config_key`、配置路径及授权输入保持不变，无读取代际的固定范围模式保持原语义。用户先说「sy 查看成交归属」、再纠正「hk市场」或「港股」时，保留已明确的账户和查询目标，使用 HK 工具重新核验，不能要求重复确认已有账户。上下文只提供查询条件，不授予跨市场或跨账户权限；真正缺失或冲突的范围仍需澄清。切换市场后重新查询，不沿用旧市场 cursor 或数据；空结果、数据不可用、账户拒绝与市场不支持必须区分。

复用归属：可信配置身份/新鲜度由 `bot.config_scope.resolve_trusted_config_scope` 统一提供给渠道、工具和记忆，授权代际由 `bot.model_config` 提供；市场解析复用 `symbol_identity.symbol_market`；Tool 参数校验复用 `bot.tools.build_tool_payload`；账户集合复用 `account_config.accounts_from_config`；只读数据复用 `agent_tools.positions`、`agent_tools.receipts`、`trades.attribution`；会话/记忆分别复用 `bot.session` / `bot.memory`。唯一新增配置名为 `bot.read_markets`，因为现有 `default_market_scope` 没有授权含义；事件 `event_type` 与归属 `symbol` 是既有 owner 的读投影/过滤扩展。检索范围：上述 owner、`config_validator.py`、`config_yaml.py`、Scene、`agent_tools.project`、Bot/channel 测试；关键词 `config_key`, `config_path`, `market`, `account`, `authority_scope`, `read_markets`。未找到可复用的 Bot 多市场权限集合；未引入第二套账本、路由器或持久状态。

拒绝方案：把固定 `us` 改为默认 `all`（扩大所有部署读取面）；让模型直接改 `config_path`（越过可信边界）；按用户问题中的 `.HK` 直接授予权限（标的身份不是授权）；在 bot.default_market_scope 上叠加 Bot ACL（混淆 Control 与只读权限）。

实现切片与验收：

1. `trusted-market-routing` 对应 S1/S2：Bot 配置解析、会话可信集合、Host 选择、数据根/账户校验、结果来源。先写失败测试：US 单市场拒绝 HK；双市场 3690.HK 选 HK；冲突 market/config_key/嵌套筛选、缺失/过期 HK 配置、未配置 HK 账户均零读取；省略市场的单/双市场行为不同；取消键一致，非默认 runtime root 不串读。
2. `records-and-isolation` 对应 S3/S4，依赖前片：Scene 事件入口、`event_type`/归属 `symbol` 读扩展、提示词、会话/记忆代际。测试 assignment 与 trade attribution 的不同来源、未证实回答、分页未尽、A→B→A 会话/记忆隔离和运行中撤权；端到端 Host fixture 验证无真实券商和通知调用。

风险：标的能提示市场，不能证明交易类型；本地事件可能滞后于券商，回答必须写证据时点。`config_path` 的兄弟运行文件只有在同一受控 runtime root 且通过身份/新鲜度校验时可用。每次受控重建都会产生新代际并隔离旧会话及个人记忆；若恢复旧文件及完全相同的元数据（包括回滚恢复），代际可能重用，需在恢复流程中检查。真实模型措辞仍需模型级验收；脚本模型测试只能证明 Host 合同与指定脚本行为。

## 保留边界

交易、账本、配置、通知与服务操作仍由原有业务模块和 deterministic Control 管理。模型没有修改这些状态的工具。既有渠道权限、去重、取消、Host 租约、outbox 和真实数据保持独立。

普通安装、受控升级与回滚仅支持 Python Bot 目标；旧 Node/Pi 发布在依赖安装、服务切换或运行时数据写入前被明确拒绝。当前代码不再提供 Pi 执行、存储转换或反向转换入口，不需要安装 Node 或 Pi 包。

旧 `pi_sessions.sqlite3`、迁移回执、备份和未知历史目录作为历史数据保留；新版不读取、重写、删除或自动转换这些数据，也不依据旧 Pi 回执决定 release 清理。未知历史目录及备份默认保留；含 `output_shared` 历史状态的 Python 发布目录也不自动删除。保留旧发布不等于允许重新激活旧 Node 运行时。

历史命令 `om bot migrate --host-db ...`（现已从 CLI 移除）曾仅用于检查或迁移既有 Host schema，不接受 `--pi-db` 也不导入旧 Pi 会话；已完成的历史回执与未完成旧 Pi 混合迁移现场仍按“不自动转换、由操作者独立核对恢复”原则保留。

## 原消息重放与待发回复权限

Wechat 当前入站消息的 `message_id`、`context_token`、`group_id` 和显式 `chat_key` 仅从当前消息顶层及既有别名按原优先级读取；保留标量转字符串、去除首尾空白和数值 `0` 的兼容行为，跳过空值、布尔值和容器。不从 `quote`、`ref_msg`、`forward`、`history` 或 `item_list` 等嵌套内容补取这些字段，文本条目 ID 也不作为当前消息 ID。缺少 ID、token 或群组时保留既有空值；会话键仍按顶层显式键 → 当前群组 → 当前用户回退。绑定刷新缺少当前 token 时返回 `missing_context`，不使用历史引用 token 更新绑定。二维码、登录等响应字段保留共享解析器原有的递归行为，响应状态码和响应消息 ID 的解析保持不变。回归见 `tests/test_wechat_clawbot_channel.py` 的嵌套元数据、文本条目 ID、引用 token 刷新、顶层别名与共享响应解析用例。

普通入站缓存由 `bot.config_scope` 和 inbound audit owner 绑定可信渠道、用户、会话、有效运行配置内容（包含账户集合）、规范配置路径与 Bot 读取代际；双市场还包含获准的另一市场配置。规范路径别名保持同一身份，运行配置内容或 Bot 配置代际改变则不能沿用旧结果。重放先核验当前 sender，再核验 scope，之后才能解析原回答；作用域缺失、不可读取或不匹配时返回 `CHANNEL_NOT_READY`，保留原成功响应并要求发送新消息，不重新执行原业务。旧无绑定记录保留但不猜测补绑。合法请求的审计查找失败明确报错，runtime 注释只以原响应 CAS 更新已录入结果，不覆盖原成功缓存；新合法失败仍正常保存。

Feishu 和 Wechat reply outbox 冻结上述权限、原接收上下文与发送配置路由。每次 claim 前和实际发送前重新核验当前权限与 scope；拒绝或缺证据返回 `authorization_blocked`，不当作空队列或 provider 成功。claim 前只延后现有下次尝试时间，不增加 attempt、延长 provider 窗口或改写冻结正文；claim 后本地阻塞保留已有 attempt fence、UUID、窗口及 UNKNOWN，不把未调用 provider 说成未知送达。已拒绝的队首延期，使其他合法回复可以继续。Feishu 的 no-reply 门禁保持；Wechat public poll 在禁回复时于待发重试的审计与队列初始化前返回 `reply_disabled`，不 claim 或改写已有待发记录；重新启用后沿用原发送标识和当前权限校验重试。stop、过期、取消及可靠 fallback 沿原 owner 处理。

Wechat getupdates 返回可解析的非零顶层状态码且未显式 `ok=true` 时，poll 返回 `POLL_FAILED`，不消费该响应的消息或更新游标；保留空对象、合法无顶层状态的嵌套响应及已有状态码优先级。serve 对显式失败结果记录固定错误日志，新的错误与日志不包含 provider 原文、游标或 token，原 HTTP 异常日志路径不变。待发重试仍先于 getupdates，因此启用回复时不能把失败响应后的零消费理解为整个轮询没有先前重试效果。

Feishu 和 Wechat 的定时回复重试在回复队列无待处理记录时只读检查。待投递、待重试、投递中以及仍有旧正文待清理的终态记录会进入原有的清理和领取流程。OM 状态和质量巡检共用只读的最近入站审计查询。SQLite 锁争用时每次等待最多 2 秒，最多重试两次，耗尽后在运行状态数据中记录读取错误。

生产 Feishu reader 重读最初绑定的 env/credential env 来源，文件缺失、不可读、异常或删除名单键不会复用它原先写入进程的旧名单；Wechat 配置来源每次从已验证 Bot 配置读取。显式 CLI 或进程名单仍按该明确来源生效，其值变化或重启才改变授权。即时公开的工具权限引导与 sender 拒绝保持原区别：未授权 sender 仍静默；合法 sender 的新结果在 scope 暂不可用时可沿同一原路由即时回复一次，仅限新录入且新入队的正文。该例外不会使旧 cache、outbox 冲突或待发重试取得权限证明。历史未绑定待发消息不自动补送或迁移；恢复合法同 scope 后，原已绑定回复才可按既有窗口重试。

Feishu 绑定配置 app_id；Wechat 绑定规范连接 profile 目录。目录不证明同路径重连后的实际 provider Bot 身份，本轮不新增凭据或账户归属规则，也未读取真实待发队列。授权检查与外部实际发送不能原子锁住配置变更；已发送消息不可回滚。新增可空绑定列不删旧数据，回滚旧代码会失去这些保护，发布/重启/补送需另行批准。

## 验证

`tests/test_bot_python_runtime.py` 覆盖共享模型传输协议与 `BotHostStore` 原子提交/取消边界；`tests/test_bot_conversation_memory.py`、`tests/test_inbound_control.py`、`tests/test_inbound_feishu_ws.py`、`tests/test_pr0a_deharness_decoupling.py` 与 `tests/test_pr0b_deharness_cutoff.py` 覆盖现役确定性控制、权限审计、回复 outbox 与旧自研 Harness 退役边界。渠道 HTTP、取消、业务工具与安装升级测试分别验证相邻边界。

同一 `deepseek-flash` 下进行两轮成对复验：完整证据直答与 Bot 工具路径都覆盖策略主要边界；报错回答都保留两条独立记录的证据边界，没有再把它们拼成因果链。结果保存在本次运行的临时目录中。复验时可用 `mktemp -d "${TMPDIR:-/tmp}/om-python-paired-XXXXXX"` 创建独立目录。这是本轮目标题的回归证据，不代表生产状态或长期可靠性统计。
