# OM 期权绩效评价

## 查询与对账

在已配置的 OM 环境中，将 `ACCOUNT` 换成要查询的逻辑账户。港股配置用 `hk`，美股配置用 `us`。配置决定读取哪个运行环境，同一实户的港美持仓只认一次，结果按币种列示。

```sh
./om option-performance report --account ACCOUNT --config-key hk --basis evaluation
./om option-performance report --account ACCOUNT --config-key us --basis evaluation --eval-view collateral
./om option-performance report --account ACCOUNT --config-key us --basis evaluation --eval-view strategy
./om option-performance report --account ACCOUNT --config-key us --basis evaluation --eval-view capital
```

Bot 可用 `/income ACCOUNT 评价` 和 `/income ACCOUNT 评价 担保`。原 `/income` 仍默认本月终结口径。CLI、Agent、Bot 和只读 HTTP 查询复用同一绩效服务。远端补证仅使用服务端已绑定的证据，客户端不能传入文件路径。

| 口径 | 回答的问题 |
| --- | --- |
| `evaluation` | 年初至实际截止时，已执行的期权交易及关联交收在本期产生多少损益？ |
| `terminated` | 期内终结的份额从开仓至终结赚亏多少？ |
| `cashflow` | 本期实际发生了哪些期权净收付？ |
| `opening_cohort` | 期间开的仓在截至观察日的后续表现如何？（未显式请求 v5 保留 `v4` 语义；显式 `contract_version=v5` 或 `opening_start`/`opening_end` 启用 `v5` 双时间窗口批次绩效；四种口径不得相加或相互替代） |

默认评价选择不晚于请求截止、覆盖所选范围的最近可靠共同持仓时点。核对 `period.valuation_end_at_ms`、`period.balance_boundary` 和 `period.snapshot_status`。事件后包含同毫秒成交，事件前排除同毫秒成交。指定日期、年月和精确端点保留原语义。无共同点时仍展示区间内可核部分。续页沿用首次请求的边界和证据摘要，证据变化后应重新查询。

## 如何读结果

- 今年整体表现按期间核算。今年新开和往年带入按原始开仓批拆分，带入只计本期变化。未挂接项单列。跨年移仓分别核旧、新腿，接股后按原批跟踪已售、余股、费用和股息。主动股价差、接股本金与重复来源不计入。
- 卖 Put、卖 Call、买 Call、买 Put 的有效开仓分别归为 CSP、CC、Long Call、Long Put。原策略说明、组合配对和担保证明各自核对。组合与 Wheel 是关联视图，不能与各腿相加。成交、数量或实户有矛盾时，争议份额待核。
- 已完成交易胜率按可核的已完结 CSP、CC 经济分支计数。当前盈利交易占比再纳入同一时点可核的未完结分支。打平仅进分母，多头独立列示盈亏。未平影响为两者未舍入值之差，以百分点显示。缺价、缺交收等不当作亏损或打平。分母为空时相应比例不可算。
- 分币种核对 `homepage[].behavior.known_subtotal` 与 `net_pnl`。完整值缺失时保留缺因。实际占用和动态划拨分别核算。单次余额、可售量或监控状态不能证明历史连续足额、完整日收益或夏普。

## 正常扫描的留存验收

1. 对每个实际参加正常扫描的富途 REAL 户逐市场检查唯一实户绑定。复用余额和持仓响应，无需额外行情查询或定时任务。模拟、烟测、未扫描或绑定冲突不能作为首份合规回执。
2. 核同次运行、同账户的 `prepared_portfolio_context.v1.json` 和 `prepared_option_positions_context.json` 均为 `ready`，配置、内容摘要和持仓来源一致。核对 `option_performance_position_evidence` 的状态。多户不能仅根据一条 `ok` 判全户成功。
3. 检查运行根下 `output_accounts/<账户>/state/evaluation_books/<实户摘要>/`。核目录权限 0700、文件 0600、`evaluation_position_book.v1`、来源摘要、有效修订及有效观察。被否决或撤销的版本可能也有文件，不能用文件数量代替验收。
4. 逐户查询核对持仓时间与期权、股票。原币现款上限按余额时间读取，监控及可售量按各自有据范围核对。冻结范围不明、过滤、冲突或缺项独立提示。以新进程在运行档自然轮换后重查同一范围，确认长期档可读。旧运行档独有的观测退出后，输入摘要可能改变。
5. 若记录为 `degraded`，先核有效响应、双清单、身份和目录权限。运行档仍在时可能暂时查得到结果。保留原始证据和更高修订，不将旧值、相邻时点或当前开关用于填补历史缺项。回退到不支持此功能的版本后保留原运行根和长期档，期间新增观测无法保证长期留存。

## 维护入口

组合成员检查由 `domain/domain/performance/attribution.py` 供两个绩效归约器共用。持仓投影的实现指纹独立校验。留存入口为 `src/application/tick_account_execution.py`，归档核验与读回在 `src/application/performance/evaluation_archive.py` 和 `evaluation_retention.py`。切版前后应对照同一数据首次读取的投影就绪状态、决策影子、正常增量刷新和旧收益查询。
