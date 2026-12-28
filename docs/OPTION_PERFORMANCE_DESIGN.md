# Option Performance Design

Status: current contract.

A broker-confirmed zero-price option close ends capital time at the execution timestamp even while
its cause is pending. In opening-cohort analysis, complete cash and fee evidence can support return;
win rate waits for the resolved cause. Default terminated income also waits for that cause. Previously accepted closes without a terminal ledger event require separate repair.

This document is the canonical owner of the option-performance contract. Current source and tests
remain the runtime authority. The default report is terminal-period option net income. Reconciliation
cashflow and opening-cohort analysis are explicit bases of the same query and reducer; there is no
dual read/write or automatic historical backfill.

## Goal

Replace the mixed performance report with one option-only statistical module that:

- calculates terminal-period net income, explicit reconciliation cashflow or opening-cohort analysis from one canonical ledger source;
- applies one calculation path to Short Put, Short Call, Long Put, and Long Call legs;
- treats strategy as attribution and grouping rather than a second calculation system;
- supports MTD, YTD, natural-month, and natural-year periods and opening cohorts;
- keeps public entry names and read-only behavior; makes terminated income the default and retains explicit cohort analysis;
- excludes stock, valuation and read-time FX while reusing persisted event-time conversion evidence.

## Non-goals

- Mark-to-market, account-total or combined stock-and-option PnL.
- Stock settlement principal, stock trades, stock fees, assigned-stock return, dividends, interest,
  margin movements, NAV, buying power, broker margin, or current holdings value.
- Custom-range queries.
- Read-time FX conversion, CNY return, or cross-currency rate aggregation. Native-currency cash and
  return metrics remain separate.
- Market marks, quote refresh, valuation evidence, or current-price collection.
- Strategy-specific formulas or inference from matching symbol, trade date, strike, or expiration.
- Data migration, report-version selection or additional aliases for the retained cohort field.
- VERSION, release, deployment, service changes, production writes, or ledger repair.

Assigned-stock reporting remains owned by its independent read model. Assignment is retained here
as terminal option income and a Short-option win-rate outcome; stock principal and stock fees stay outside.

## Success Signals

The refactor is complete only when all of the following are true:

1. The report calculation materializes one current `trade_events` snapshot through the ledger
   application API and projects it once. Position lots, economic allocations, fees, lifecycle state,
   and strategy attribution are derived from that snapshot rather than joined from independent report
   sources.
2. All metrics use one canonical projection. Default income selects terminal contract-share facts;
   reconciliation selects cash events; explicit cohort analysis selects opening contract-share facts. A public adapter, renderer, bridge, or
   strategy view does not recalculate cash, capital-days, or win rates.
3. In explicit opening-cohort analysis, for a complete currency, `option_net_cashflow.total.amount =
   option_net_cashflow.open.amount + option_net_cashflow.terminated.amount`. Each component carries
   its own status. An expired share with unresolved terminal state may leave `total` observed while
   making `open` and `terminated` partial rather than being forced into either side.
4. Parent totals and every dimension conserve contract counts, cash, and capital-days before rates are
   calculated.
5. The report contains no stock, valuation, quote or read-time FX fields. Its root income/cash CNY
   total is backed by persisted event-time `cash_conversion.v1` evidence, never current FX.
6. `./om option-performance report`, `option_performance_report`, and `/income` keep their names and
   produce the same canonical facts for equal inputs.
7. Unsupported old parameters fail explicitly; none is silently ignored or translated.
8. Missing evidence fails closed only for metrics that depend on it, without an estimated or
   synthetic result. Missing fees make affected cash flow, return, and close-based win outcomes
   partial; they do not suppress an independently proven lifecycle outcome.
9. Every public entry preserves the same `INPUT_ERROR` or `READ_ERROR` classification for the same
   report failure and publishes no business data on error.
10. A fully executed aggregate report declares `coverage.status=complete` and
    `complete_for=full_query` independently of metric-level `quality.status`; partial fee, lifecycle,
    or capital evidence remains partial and is never promoted to a complete metric.
11. Bot may admit a supported partial answer when the report covers the full requested scope and
    the answer preserves the report's missing-data and freshness limits.

## Current Facts and Constraints

The option-only report uses canonical projection, natural-period windows and fail-closed evidence.
Current public contracts include:

- Report bodies declare `option_performance.report.v4` for `basis=terminated`, `basis=cashflow`,
  and legacy `basis=opening_cohort`, and declare `option_performance.report.v5` when the caller
  explicitly opts into v5 `basis=opening_cohort` via `contract_version="v5"` (including
  `period`/`month`/`year` opening shortcuts) or explicit `opening_start` + `opening_end`
  (optional `observation_date`, `Asia/Shanghai`). Identical legacy requests keep v4 semantics.
- The v5 `opening_cohort` contract uses a two-phase pre-projection cutoff
  (`src/application/ledger/api.py::project_trade_event_log_as_of`) that resolves voids and
  bidirectional `adjust.opened_at` first so post-`observation_date` economic events cannot affect
  historical projections, fatal diagnostics, or combo attribution, then reduces cohort facts in
  `domain/domain/performance/opening_cohort.py::reduce_opening_cohort_performance`.
- v5 retires `option_net_cashflow` in favor of `cohort_cashflow` (`opening_*`, `subsequent_*`,
  `cumulative_net_cashflow`) and `cohort_income` (`realized_net_income`, `remaining_net_cashflow`,
  `final_net_income`), publishes separate `sell`/`buy` `trade_quality`, exact simple-annualized
  and average-capital denominators in `capital_efficiency`, multi-dimensional `group_by`, and
  ten nullable strategy-research fields. Non-zero foreign FX quotes in v5 must satisfy
  `rate_timestamp < observation_end_exclusive_ms`, while identity-verified `zero_identity`
  conversions remain `observed` `0.000000` for zero-amount cash facts and are never used for
  non-zero foreign capital.
- Default `basis=terminated` uses terminal-time income; `basis=cashflow` is reconciliation;
  `basis=opening_cohort` preserves v4 opening-batch calculations unless v5 is explicitly requested.
  Only the selected income/cash metric is published.
- The pure offline entry and live service share the domain reducer. Explicit supplemental/replacement
  fee inputs affect only period cash; original cohort metrics still use ledger-attached fees.
  Frozen archive provenance is content/time validated, not independently authenticated;
  see [Offline Contract](OPTION_CASHFLOW_OFFLINE_CONTRACT.md).

- `PeriodRequest` and every public facade accept `mtd|ytd|month|year` with exactly one matching
  selector.
- `src.application.performance.service._serialize_report()` declares aggregate coverage and period
  freshness at the source; the Python Host passes those source-owned declarations through its
  redacted, size-bounded model observation.
- Root `option_net_cashflow.cny_total` reuses persisted event-time `cash_conversion.v1` facts. It is
  partial/null when any required conversion is absent or invalid; no report read fetches current FX.
- New market-FX cash conversions use `event_time_market_fx`: the latest verified quote at or before
  the cash event, evaluated by `domain.domain.fx_quote_policy`, the same session/holiday policy used
  for current capacity. A verified continuous closure permits carry until the next session opens;
  a session gap, missing source time, or unknown calendar leaves CNY pending. Capture time never
  replaces quote time. Both evidence capture paths preserve identical original pair facts.
  The old first-observation-per-Shanghai-day policy is read-only compatibility for existing snapshots.
  Explicit official/correction evidence retains its existing controlled selection contract.
  Ordinary backfill only fills missing/invalid conversions; it does not replace valid snapshots.
- Fee enrichment reuses an existing cash conversion only after validating it against the preceding
  fee cash fact. It retains all original quote/calendar provenance; a legacy official business-day
  carry-forward keeps the canonical seven-day window;
  corrupt or unverifiable evidence is replaced by pending evidence rather than re-signed.
- The Python Host reports the actual terminal error with a public `run_id`, without exposing
  private provider or tool diagnostics.

Historical rows may still lack
complete fee or lifecycle evidence; that is metric quality, not query coverage, and the report must
not estimate, infer, or backfill it during a read.

## Ownership and Data Flow

```text
SQLite trade_events
  -> src.application.ledger.api: materialize once + canonical projection once
  -> effective option-lot and weighted economic-allocation facts
  -> domain.domain.performance: contract-share facts and all metric reductions
  -> src.application.performance: request/scope orchestration only
  -> option_performance_report
  -> CLI / Tool Gateway / Control / Bot / Feishu renderers
```

Ownership boundaries:

- `src.application.ledger.api` is the only repository boundary used by the report.
- The ledger projection owns event validity, event order, effective opening economics after valid
  adjustments and voids, target-lot matching, remaining contracts, explicit strategy linkage, and
  proportional allocation with deterministic rounding.
- Fee provenance, fee facts, and domain money precision are ledger-owned or lower-level primitives.
  `domain.domain.ledger` must not import `domain.domain.performance`.
- `domain.domain.performance` owns terminal-event selection, period cash-event selection, cohort selection, contract-share state, native and persisted-FX CNY
  net cash flow, capital-days, win counts, dimensions, aggregation, and quality.
- `src.application.performance` loads the frozen event stream, normalizes scope, and calls the domain
  owner. It does not load assigned-stock rows, evidence repositories, marks, rates, or quotes.
- Public adapters validate inputs and project the domain result. They do not calculate business facts.
- Renderers translate field labels only.

A frozen read is deliberately small: one request materializes one ordered event tuple, computes one
deterministic `ledger_input_hash`, and projects that tuple once. It does not require a snapshot table,
long-lived database transaction, new repository interface, or persisted report revision.

The report-facing full projection has two deterministic phases inside the ledger owner:

1. Validate and deduplicate the complete materialized tuple, resolve the current valid void graph, and
   fold surviving opening-economic and attribution adjustments by `(event_time_ms, event_id)` into
   their target opening facts.
2. Admit economic open/close/expiry/assignment/exercise events before `end_exclusive_at_ms`, then replay
   them once from the effective opening facts to produce lots and allocations.

The complete tuple is resolved before request scoping so a late void or adjustment cannot be detached
from its target. Tuple identity, deduplication, and the control-target graph are structural checks.
Projection facts and recoverable diagnostics carry the account and broker of their economic event or
resolved target. After that graph is resolved, `domain.domain.performance` applies the normalized
account/broker scope to both facts and diagnostics before metric quality is aggregated. A fully
resolved diagnostic outside the requested scope is ignored. A missing scope dimension that prevents
safe exclusion remains relevant to the intersecting known scope; a diagnostic that cannot be linked to
any account, broker, or safe target is a structural projection failure.

Valid void and adjust controls recorded after the cutoff may restate an already admitted target, but
they cannot admit post-cutoff cash or lifecycle events. A voided control has no effect. Opening fields
eligible for pre-replay restatement are opening time, original contracts, premium, strike, expiration,
multiplier, currency, and explicit strategy attribution. Derived-state repair fields such as
`contracts_open`, `contracts_closed`, `status`, and close metadata do not manufacture performance
allocations; if they cannot be reconciled to admitted lifecycle events, allocation coverage is
`partial`.

After adjustment folding, the effective `opened_at_ms` must be positive and no later than every
admitted terminal event for that opening lot. Its `expiration_ymd` must not precede the effective
opening date in `Asia/Shanghai`. Every occupied-capital segment is a half-open interval with
`start_at_ms <= end_exclusive_at_ms`; equality is a valid zero-duration segment. A temporal violation
makes the whole affected opening allocation unavailable with `economic_adjust_invalid` before the
performance reducer runs.

Original contracts must also be at least the admitted terminated contracts, all allocations plus the
residual-open segment must conserve original contracts, and opening cash and fee allocations must
conserve the effective opening facts. Conservation failure leaves the affected allocation unavailable
with `economic_adjust_non_conserving`; performance never repairs either failure downstream.

`PositionLot` and `OptionEconomicAllocation` are derived projections, not additional data sources.
Event-level actual fee provenance and explicit strategy linkage remain part of the canonical event
stream.

## Period and Cohort Contract

Public period kinds are exactly `mtd`, `ytd`, `month`, and `year`. Dates use `Asia/Shanghai`.

- MTD starts on the first calendar day of the `as_of_date` month.
- YTD starts on January 1 of the `as_of_date` year.
- Natural month requires `month=YYYY-MM`. A past month ends at the next local midnight after its last
  calendar day; the current month ends at the frozen `report_now_ms + 1`.
- Natural year requires `year=YYYY`. A past year ends at the next local midnight after December 31;
  the current year ends at the frozen `report_now_ms + 1`.
- Future natural months and years are invalid. `month` and `year` do not accept `as_of_date`.
- `as_of_date` is inclusive and may be T-1.
- T-1 means an explicitly selected latest complete source/trading date; the report never implements it
  as `today - 1 calendar day`.
- One `report_now_ms` is frozen during request contract preparation. Its `Asia/Shanghai` calendar date
  is the request `operating_date`; natural-selector attestation and canonical period normalization use
  that same instant, including across a local-midnight boundary. The derived `operating_date` and
  existing `reference_year` are model-visible reference context; raw `report_now_ms` is Host-only
  execution context, not a public report or model tool argument.
- When `as_of_date` is omitted or equals `operating_date`,
  `end_exclusive_at_ms = report_now_ms + 1` and freshness is `current`.
- For a past `as_of_date`, `end_exclusive_at_ms` is the next Asia/Shanghai local midnight and freshness
  is `historical`.
- `start_at_ms` is the Asia/Shanghai local midnight at the selected period's start date. Event admission uses the
  half-open window `[start_at_ms, end_exclusive_at_ms)`.
- `statistic_days = (end_exclusive_at_ms - start_at_ms) / 86,400,000`. It is an exact decimal duration:
  a past complete date produces whole days, while a current partial date produces fractional days.
- Automatic latest-complete-day discovery is outside this module. A caller that requires completed
  data passes the selected T-1 `as_of_date` explicitly.

`period_option_net_cashflow` selects option cash facts by their own effective time, including closes
whose openings predate the period. Trade-attached fees use trade time. Independently evidenced fees
use their explicit effective time; later corrections of attached fees restate the original trade period.

For explicit `basis=opening_cohort`, `option_net_cashflow`, rows/breakdowns, wins and returns
select by each leg's opening date.
A leg is admitted when its opening date falls in
the requested period window. For an admitted leg, all canonical lifecycle cash and state transitions
before `end_exclusive_at_ms` participate. A close inside the period for a leg opened before the period
is not admitted to the cohort metrics; it does participate in period cash.

Strategies do not have a separate opening date. Each member leg independently passes or fails the
cohort test.

## Canonical Statistical Leg Facts

The calculation first produces one logical fact stream at opening-lot and weighted contract-share
granularity. One fact represents an allocation segment with a positive `contracts` weight; it is not
one object per physical contract. The implementation reuses `OptionEconomicAllocation` and emits at
most one residual-open segment per lot. It does not add a persisted table or a parallel rematching
model.

Each fact must prove:

- open lot and source event identity;
- account, broker, underlying symbol, currency, multiplier, option type, and position side;
- one of four leg types: `sell_put`, `sell_call`, `buy_put`, `buy_call`;
- effective opening time, opening price, original contracts, and remaining contracts at
  `as_of_date` after canonical adjustment and void replay;
- terminal event, terminal kind, and terminal time for a terminated share;
- allocated opening cash, opening actual fee, terminal cash, and terminal actual fee;
- occupied-capital segments and capital-days;
- effective exclusive attribution strategy and canonical group/link identities;
- completeness and missing reason codes.

Opening cash and opening fees are allocated proportionally when part of a lot terminates. The final
terminated share absorbs the rounding remainder. A close spanning multiple lots allocates close cash
and its actual fee through the canonical ledger allocation; the final allocation absorbs its rounding
remainder. Cash and fee conservation must hold exactly at the domain money precision.

## Contract-Share State Transitions

```text
open
  -> partially terminated + remaining open
  -> fully terminated
  -> unresolved_after_expiry
```

Terminal kinds are buy-to-close, sell-to-close, expiry, assignment, and exercise. Valid voids remove
their superseded economic transition during canonical replay; a replacement event is a new transition.

- An open, unexpired share at `as_of_date` contributes to `open` net cash flow.
- A closed, expired, assigned, or exercised share contributes to `terminated` net cash flow.
- A partial close splits the opening cash, opening fee, capital, and contracts between those states.
- A share past its expiration date without complete, non-conflicting terminal evidence becomes
  `unresolved_after_expiry`. It is neither normal open nor terminated, is excluded from both win-rate
  sides, and makes the affected open/terminated cash split and return partial.
- Attribution binds to the opening lot. Close, expiry, assignment, and exercise inherit it.
- An economic adjustment may restate opening time, contracts, premium, strike, multiplier, currency,
  or expiration only through canonical ledger replay. It must preserve contract, opening cash, and fee
  conservation across already allocated and remaining shares and satisfy the projection's temporal
  invariants; otherwise the complete affected opening allocation fails closed.
- A later confirmed attribution-only correction may restate historical strategy grouping, but it
  never changes transaction dates, cash signs, or the leg's opening cohort.

Lifecycle admission is bounded by economic time through `end_exclusive_at_ms`. A currently valid
administrative void or correction may restate an already admitted historical event even when the
correction was recorded later; it must not introduce post-cutoff economic cash or lifecycle activity.
The request-wide `ledger_input_hash` identifies the exact current-ledger snapshot used for that
restatement.

Broker-authoritative lifecycle evidence is required. A missing or ambiguous expiration, exercise, or
assignment state is unresolved rather than guessed from expiration or holdings. Until the canonical
source proves the exact capital stop boundary for `unresolved_after_expiry`, its affected return is
partial/null rather than continuing capital to `as_of_date` or inventing a settlement delay.

## Metric Contract

### Default Terminal-Period Option Net Income

The default public query is `period=mtd, basis=terminated`, displayed as **本月已终结期权净收益**.
YTD and natural periods use the same rule over their selected windows. The root metric is
`terminated_option_net_income`: `by_currency[currency] -> amount, status, missing`, with a root
`cny_total -> currency, amount, status, missing`.

### Independent Option Cash PnL Distribution (`sell_option_cash_distribution` / `buy_option_cash_distribution`)

To prevent high-win-rate short-option profiles from obscuring tail losses, reports expose an independent cash distribution block decoupled from lifecycle `win` (where an assigned Short Put has `win=False` even with positive option premium):

- Classifies terminated lots strictly by net option cashflow sign (`> 0` win, `< 0` loss, `== 0` breakeven), aggregated per `WeightedOptionFact.open_lot_id` so split-lot closes do not understate `max_single_loss`.
- Excludes open shares (`excluded_open_contracts`) under `basis=opening_cohort`, returns `status="not_applicable"` (`reason="cashflow_reconciliation_basis"`) under `basis=cashflow`, and marks `status="partial"` (`zero_losses_confirmed=False`) whenever any cash/fee evidence is missing.
- Always pairs rendered win-rate summaries with per-currency payoff ratio, average win/loss per contract, max single loss, and the explicit disclaimer: `以上为期权现金盈亏分布，不含指派后正股持有损益`. Assigned stock PnL remains owned by `domain/domain/assigned_stock.py`.

Within each currency, only selected terminated slices enter lot aggregation. Any slice with missing
cash/fee evidence excludes its whole lot from counts, cash totals and contract denominators; evidence
gaps in excluded nonterminated slices do not make this distribution partial. Complete lots are
processed in sorted lot-ID order, and currencies and missing-reason tuples remain sorted.

Average wins and absolute average losses use their respective contract counts and money rounding
before the payoff ratio is calculated. Expectancy includes breakeven contracts in its denominator.
`max_single_loss` remains the negative cash total of the worst complete lot. Missing evidence makes
the currency and overall distribution partial, even when complete sibling lots contribute values;
zero losses are confirmed only for an observed currency with at least one complete lot and no losses.

These rules remain inside `weighted_reducer.py`: `_cash_distribution` combines currency results,
`_cash_distribution_for_currency` classifies lots and sets currency evidence status,
`_complete_cash_lot_totals` admits and aggregates complete lots, and `_cash_contract_metrics` calculates
the contract-weighted values in their established Decimal and rounding order.

Select disjoint option shares whose actual terminal event falls in the Shanghai half-open period,
regardless of their opening date. Include buy-to-close, sell-to-close, authoritative expiry,
assignment and exercise. A partial close admits only its ended shares. Exclude still-open shares
and future terminal events. Net income is allocated opening option cash plus terminal option cash,
minus allocated actual opening fees and actual terminal option fees. Stock settlement principal,
stock fees and subsequent stock returns never enter this metric.

Reuse ledger economic allocations and the existing fee, lifecycle, capital and strategy owners.
Missing actual fees produce partial/null for the affected currency. A zero-price economic close
with `cause_pending` contributes income when its allocated cash, actual fees, identity, quantity,
closing time and capital are complete and no other evidence conflict exists. Its reason and win
classification remain unknown: row/report quality and win rate stay partial, while native income
and return metrics are observed. A missing terminal event or conflicting terminal evidence still
blocks the affected income and return metrics; no expiry income or zero is inferred. Physical settlement
and expiry cannot carry nonzero option principal; the period-cash owner's validation also guards
terminal income. This includes `event_type=close` with `close_type` equal to `assignment`,
`exercise`, `expire_auto_close`, `expire_close`, `expiration_close`, `expiration_zero_close`, or
`expired` (trimmed and lowercased, as in terminal classification). Nonzero option prices on these aliases produce
`physical_settlement_option_cash_invalid`: affected period gross/total cash, terminal income and
their CNY totals are partial/null, and report quality is partial. Valid zero-price assignment,
exercise and expiry keep period option principal at zero, preserve actual option fees and admit
allocated opening premium minus actual option fees to terminal income, excluding stock settlement
principal and stock fees. Native income can remain observed when only CNY conversion is missing.

CNY uses original event-time conversion evidence. Allocate opening gross CNY by contract shares;
allocate opening fee CNY by the ledger's actual fee allocations. Cumulative rounding in canonical
allocation order conserves the original conversion across partial closes and reporting periods.
Never include the full opening-event amount for a partial close. Terminal cash uses its own event FX.

Rows and every breakdown use the same terminal selection and expose `terminated_option_net_income`
in place of the cohort cash key; there is no open/terminated cash split in this basis. Win-rate
classification and principal formulas below remain unchanged, but their samples are the selected
terminal shares. Return duration is opening to actual termination, with the existing one-day floor.
Actual daily occupied principal remains independently based on period overlap including carry-in.
Late reason confirmation preserves the economic closing time, period and capital duration; actual
fee corrections still change income through the existing fee owner. Consumers must honor each
metric's status rather than hiding observed money whenever overall quality is partial. This is an
intentional null-to-number behavior correction within `option_performance.report.v4`; fields, types,
selection rules and formulas are unchanged, as are independent fee, capital and historical FX gates.

### Period Option Net Cash Flow


Explicit `basis=cashflow` is the reconciliation summary. Its public Chinese name is **期间期权净现金流**. The root `period_option_net_cashflow` selects
cash facts in `[start_at_ms,end_exclusive_at_ms)` and has no open/terminated split:

```text
schema_version = period_option_net_cashflow.v1
selection = cash_event_effective_time
time_policy = trade_event_time_with_explicit_fee_effective_time
fee_mode = actual | simulated
by_currency[currency]
  total, gross, fees -> amount, status, missing
cny_total -> currency, amount, status, missing
status, missing, fact_count
```

Sale receipts are positive; purchase payments are negative; fees are signed cash (negative charge,
positive refund). Complete `total = gross + fees`. Missing facts stay partial; no live FX is fetched.
This is trade/effective-time cash, not a settlement-date statement or realized profit. Expiry does
not rebook opening premium; physical stock settlement is excluded. Period fact details and attribution
remain in domain `cashflow_facts`, not normal summary or cohort `rows`.

A replacement fee suppresses the whole attached fee and must have the original trade time.
Correcting -2 to -3 in a later snapshot restates the original period. A distinct new -1 debit or +1
refund needs a separate identity and its own evidenced effective time; it does not suppress the
attached fee. The optional offline `fee_cash_events` inputs affect only this period metric, not
legacy cohort cash/returns. Full input, visibility and fee contracts live in the
[Offline Contract](OPTION_CASHFLOW_OFFLINE_CONTRACT.md).

### Opening-Cohort Option Cash Result

Explicit `basis=opening_cohort` retains **开仓批次期权现金结果**. Its compatibility key is `option_net_cashflow`;
its numbers, components and original return numerator remain unchanged. It overlaps with period cash
and must not be added to it. The following formulas apply to the admitted opening cohort only:

```text
开仓批次期权现金结果
  = 卖出期权成交金额
  - 买入期权成交金额
  - 实际手续费

开仓批次期权现金结果
  = 持仓中期权净现金流
  + 已终结期权净现金流
```

Each native-currency component is an independent metric value:

```text
total       -> amount, status, missing
open        -> amount, status, missing
terminated  -> amount, status, missing
```

`amount` is null only when that component cannot be proved exactly. Component status does not
implicitly downgrade a complete sibling component.

The root additionally publishes one audited presentation total:

```text
cny_total -> currency=CNY, amount, status, missing
```

It validates and sums each included event cash fact's persisted `cash_conversion.v1` `amount_cny`
once. Missing, pending, or invalid conversion evidence makes `amount=null` and `status=partial`; it
never triggers a current-rate lookup. Breakdown bundles and native-currency returns do not add CNY
variants.

Sell-to-open and sell-to-close are positive option cash. Buy-to-open and buy-to-close are negative
option cash. Fees are subtracted exactly once. Stock principal and every stock-side fee are excluded.

Only actual fee evidence, including explicit actual zero, is admissible. Estimated or missing fees do
not enter the metric. Every cash component containing a share with a required non-actual fee has null
`amount` and `partial` status; a complete sibling component remains observed. Known gross cash may
remain in audit rows but is not published as net cash flow.

Exercise follows the same fee-provenance rule: the canonical lifecycle event carries an actual option
fee, an explicit broker-authoritative zero, or a missing status. Exercise settlement is not assumed to
be fee-free merely because its stock principal is excluded.

For `unresolved_after_expiry`, complete recorded option cash may still contribute to the total net cash
flow. Because the share cannot be classified as open or terminated, the affected currency's
`total` component may remain `observed`, while `open` and `terminated` are `partial` with null amounts.
The complete-state conservation equality is not claimed.

### Short-option Win Rate

The public Chinese name is **卖出期权胜率**.

```text
卖出期权胜率
  = (到期未指派张数 + 净现金流 > 0 的买入平仓张数)
    / 已终结且结果完整的卖出期权张数
```

The bought-to-close share's net cash includes its allocated opening credit, allocated opening actual
fee, closing debit, and closing actual fee.

### Long-option Win Rate

The public Chinese name is **买入期权胜率**.

```text
买入期权胜率
  = 净收益 > 0 的卖出平仓张数
    / (结果完整的卖出平仓张数 + 到期作废张数)

卖出平仓份额净收益
  = 卖出回款
  - 分摊的买入开仓成本
  - 分摊的开仓实际手续费
  - 平仓实际手续费
```

Exercise classification uses broker-authoritative evidence only.

### Win-rate Evidence Matrix

Win-rate eligibility is determined by terminal outcome, not by one report-wide fee gate:

| Leg | Terminal outcome | Required evidence | Eligible | Win rule |
|---|---|---|---|---|
| `sell_put` / `sell_call` | expiry without assignment | complete, non-conflicting lifecycle evidence | yes | win |
| `sell_put` / `sell_call` | assignment | complete, non-conflicting lifecycle evidence | yes | not a win |
| `sell_put` / `sell_call` | buy to close | allocated opening credit, actual opening fee, closing debit, and actual closing fee | only when complete | win iff allocated net cash is greater than zero |
| `buy_put` / `buy_call` | sell to close | allocated opening cost, actual opening fee, closing proceeds, and actual closing fee | only when complete | win iff net income is greater than zero |
| `buy_put` / `buy_call` | expiry worthless | complete, non-conflicting lifecycle evidence | yes | not a win |
| `buy_put` / `buy_call` | exercise | broker-authoritative exercise evidence | no | excluded because stock economics are outside this module |
| any | open or unresolved | complete terminal outcome is absent | no | excluded |

The public value/status contract is deterministic:

| Outcome coverage in the admitted opening cohort | Proven eligible contracts | Published counts | `rate` | `status` |
|---|---:|---|---|---|
| complete | greater than zero | proven winning and eligible contracts | winning / eligible | `observed` |
| complete | zero | `winning_contracts=0`, `eligible_contracts=0` | `null` | `not_applicable` |
| incomplete because an outcome's required evidence is missing or conflicting | any | proven winning and eligible subset only | `null` | `partial` |

An unexpired open share and an authoritatively proven Long exercise are intentional exclusions and do
not make outcome coverage incomplete. `unresolved_after_expiry`, conflicting terminal evidence, or a
close-based terminal outcome missing evidence required by its net-cash rule does make coverage
incomplete. Counts remain audit facts for the proven subset, but no partial-subset rate is published.

Actual fees are therefore required for buy-to-close and sell-to-close outcomes because those win
rules depend on net cash. They are not required for expiry-without-assignment, assignment, or
worthless-expiry classification. An affected cash-flow component may be partial because a fee is
missing while an independently proven lifecycle-based eligibility and win flag remain available; the
aggregate win-rate value and status still follow the table above.

### Option Return

The public Chinese name remains **期权收益率**. The annualized companion is **年化收益率**.

```text
计入占用天数 = max((计时结束时间 − 原始开仓时间) / 86,400,000, 1)
资本天数 = Σ(每份合约占用资金 × 该份计入占用天数)
平均占用资金 = 资本天数 / 统计天数
期权收益率 = 期权净现金流 / 平均占用资金
           = 期权净现金流 × 统计天数 / 资本天数
年化收益率 = 期权净现金流 / 资本天数 × 365
```

Each terminated allocation and open residual uses its original opening time: a terminal share ends
at its admitted actual terminal time, and an open share ends at the contractual expiry-day end
(Asia/Shanghai midnight immediately after `expiration_ymd`), rather than the report cutoff.
A terminal event after the report cutoff is not admitted; that quantity remains open for that report.
Each disjoint contract share has a minimum of one day (24 hours), including a valid zero-length holding.
Longer durations retain fractional days: 36 hours count as 1.5 days. Crossing midnight does not add an extra day. Partial
closes apply this floor separately to the closed quantities and the remaining open quantity; they
do not repeatedly floor chronological inventory intervals or count the same contracts twice.

The floor applies only after identity, positive-capital and terminal-evidence checks. An end time
before the opening time or unavailable/conflicting required terminal evidence remains unavailable.
The reporting period's `statistic_days` is unchanged. Current and historical report reads recompute
capital-days using this rule without rewriting ledger events or their timestamps. Expiry without
required terminal evidence does not synthesize a closure or a win; the return remains unavailable.

Returns containing open quantities assume holding those quantities through expiry; they are not
settled performance. A later early close or assignment changes the duration and net cash to actual
terminal evidence. For an unchanged open fact before expiry, capital-days and annualized return do
not depend on when the report is read; period return still depends on `statistic_days`.
`average_occupied_capital` remains capital-days divided by reporting statistic-days. When open
quantities contribute future duration, this is an equivalent denominator for the reported return,
not actual average capital used during elapsed reporting time, and can exceed the position principal.

The return numerator is the native currency's `option_net_cashflow.total.amount`; it never substitutes
the open/terminated split.

### Actual Daily Occupied Principal

The root-only `daily_occupied_capital` metric is displayed as **日均占用**:

```text
实际资本天数 = Σ(每份本金 × 统计期内实际未了结毫秒数 / 86,400,000)
日均占用 = 实际资本天数 / 已经过的统计天数
```

Include option lots opened before the selected window, including shares closed during that window.
Clip each disjoint closed share and residual to the reporting window: start at the later of opening
and window start; end at the earlier of actual terminal and cutoff, or cutoff for residuals.
Future closes remain unsettled at cutoff. Intraday durations retain fractions without a one-day
floor; weekends and idle time remain in the elapsed denominator. A completed natural month uses
its actual calendar days, rather than a fixed 30-day denominator.

Use the same native-currency principal basis listed below. This measures option principal, not
broker margin. It is independent of `option_return.average_occupied_capital` and is **not the
return denominator**. Rows, breakdowns, returns and wins use the selected terminal or opening basis.

Each currency reports `amount, status, missing`. Unavailable/conflicting terminal or principal
evidence and affected economic diagnostics produce `amount=null, status=partial`; never infer an
expiry closure. Fee, cash FX, and strategy attribution gaps alone do not block principal. Its
completeness is reported by its own status and missing reasons, independently of root quality.
Known-currency zero occupancy is observed zero; an entirely empty scope has an empty currency map.
Default/summary Tool Gateway and CLI reads preserve the metric; row/breakdown pages retain their
selected terminal/cohort shape. Bot displays partial amounts as “-（证据不完整）”.

Occupied-capital basis:

- `sell_put`: strike × multiplier × remaining contracts;
- `sell_call`: strike × multiplier × remaining contracts;
- `buy_put`: opening premium × multiplier × remaining contracts;
- `buy_call`: opening premium × multiplier × remaining contracts.

The Short Call basis is a standardized statistical denominator. It is not maximum loss and does not
claim to equal broker margin. Fees affect only the numerator. Stock value, stock cost, broker margin,
buying power, collateral netting, and strategy-level margin offsets are excluded.

Returns are native-currency metrics. A complete positive capital denominator with complete net cash
produces a rate. Missing net cash or capital evidence produces `partial` with null rate. No admitted
cash and no admitted capital produces `not_applicable`. Aggregate returns sum cash and capital-days
first; rates are never averaged.

## Dimensions and Strategy Attribution

`domain/domain/strategy_membership.py` owns strategy metadata resolution, exclusive option-strategy
membership, and CSP/CC parent-universe membership for every report consumer.

The report supports these dimensions:

- opening year and opening month, derived from the leg opening date;
- account;
- native currency;
- leg type;
- exclusive attribution strategy;
- underlying symbol.

Opening year/month breakdowns remain dimensions derived from each leg's opening date; they do not
replace or reinterpret the selected period kind.

Exclusive attribution strategy values are:

| Attribution | Required membership |
|---|---|
| `csp` | ordinary Short Put, including the Put that starts a later Wheel |
| `cc` | ordinary Short Call |
| `csp_lc` | explicit Short Put + Long Call group |
| `cc_lp` | explicit Short Call + Long Put group |
| `wheel` | subsequent Short Call explicitly linked to assigned stock |
| `unassigned` | bought leg without an explicit supported combination |

Default attribution is deterministic:

- an ungrouped Short Put is `csp`;
- an ungrouped Short Call is `cc`;
- an ungrouped Long Put or Long Call is `unassigned`;
- a combination is never inferred from matching symbol, date, strike, or expiration.

Combination identity:

- CSP+LC requires one explicit `strategy_group_id`, equal positive contracts, the same
  account/symbol/currency/multiplier, Put strike below Call strike, and Put expiry on or before Call
  expiry. A confirmed cross-expiry group remains valid for statistics.
- CC+LP requires one explicit `strategy_group_id`, equal positive contracts, the same
  account/symbol/currency/multiplier/expiry, and Call strike above Put strike.
- Wheel attribution requires an explicit `source_stock_lot_id`; the starting Short Put and stock are
  not members of the Wheel group.

The existing `match_post_trade_combo_pairs` reconciliation owner produces confirmable inferences for
two disjoint signed-leg families:

- Short Put + Long Call for CSP+LC;
- Long Put + Short Call for CC+LP.

The persisted inference shape remains unchanged: `put_*` fields identify the Put leg and `call_*`
fields identify the Call leg. No `pair_kind` column, new inference table, or schema version is added;
the exact family is derived from `option_type + position_side` in the two signed lot snapshots. Those
snapshots already participate in `input_snapshot_hash`, so a side or leg change invalidates
confirmation. Matching, current-ledger revalidation, confirmation, and supersede/void must accept only
the two families above and reject every other signed combination. Candidate exposure may strengthen
CSP+LC evidence; CC+LP never adopts a CSP+LC candidate-exposure grade and its structural match still
requires the same explicit human confirmation before any ledger adjustment is written.

The existing `confirm-combo` write boundary remains the only public confirmation path. It is extended
minimally rather than adding another command or identity schema:

- existing CSP+LC confirmation, role names, `combo_identity.v2` payload, and identity hash remain
  unchanged;
- CC+LP confirmation accepts exactly one Short Call and one Long Put with equal positive contracts,
  the same account/symbol/currency/multiplier/expiry, and Call strike above Put strike;
- after validating the caller's expected input hash, that same confirmation transaction writes two
  idempotent `adjust` events to `trade_events`. Both carry `strategy=combo_yield`, the same
  `strategy_group_id` from the confirmed inference and its inference identity, with roles `short_call`
  and `long_put` respectively. Event/idempotency identities are deterministic from inference identity
  plus role, and the transaction records those event identities while transitioning the inference to
  `user_confirmed`;
- CC+LP does not create or mutate `combo_identity.v2`. Its canonical proof is the surviving confirmed
  adjustment-event pair in the one ledger source.

The full ledger projection recognizes CC+LP membership only when both effective adjustment events
survive and still prove the exact pair. A missing, voided, or conflicting member leaves the Short Call
as `cc`, the Long Put as `unassigned`, and the affected strategy breakdown `partial`; valid leg totals
remain available. Repeated confirmation is idempotent, a stale expected hash is rejected, and existing
adjust/void semantics supersede or remove the pair. The read-only report consumes only the effective
`trade_events` projection; it never reads proposal or inference tables, infers historical pairs, or
backfills them.

CSP and CC parent universes are derived from leg type, not exclusive attribution:

- CSP universe contains every `sell_put`, including the Put leg attributed to CSP+LC.
- CC universe contains every `sell_call`, including CC+LP and Wheel Calls.
- bought legs never enter the CSP or CC parent-universe metrics.

One leg may therefore appear once in its parent universe and once in its exclusive strategy detail.
Those views are overlapping filters, not additive siblings.

Every breakdown sums member net cash, capital-days, winning contracts, and eligible contracts, then
recomputes return and win rates. It never averages member rates.

## Shared Metric and Row Contract

Metric status reuses the existing domain vocabulary exactly:

- `observed`: complete evidence and a defined value;
- `partial`: admitted scope exists but required evidence is incomplete;
- `not_applicable`: facts are complete but the metric has no denominator.

The shared enum also contains `not_observed`, but a successful target report does not emit it.
Failure to prove the requested ledger scope is an unavailable/error result, not a successful business
payload with an unobserved metric, bundle, or root quality.

`missing` is a deterministically sorted list of stable reason-code strings. The initial public reason
codes are `fee_missing`, `fee_estimated`, `exercise_fee_missing`, `terminal_evidence_missing`,
`terminal_evidence_conflict`, `capital_identity_missing`, `capital_non_positive`, `currency_conflict`,
`economic_adjust_invalid`, `economic_adjust_non_conserving`, and `strategy_attribution_conflict`.
The CNY total may additionally emit `cash_conversion_event_missing`, `cash_conversion_missing`,
`cash_conversion_pending`, `cash_conversion_invalid`, `cash_conversion_corrupt:<issue>`, or
`option_cash_missing`. Diagnostics may add event/lot identities and details, but public adapters do
not rename reason codes.

Public JSON uses strings for identities, dates, enums, currencies, and reason codes; integers for
timestamps and contract counts; JSON numbers for money, capital, `statistic_days`, and rates; booleans
for eligibility/outcome flags; and `null` for unproved nullable values. Domain calculations remain
Decimal and apply domain precision before the one public serializer converts them. Objects use sorted
keys and lists use the deterministic ordering defined here.

Every breakdown uses the selected terminal or opening-cohort bundle. The cohort shape below is
retained for explicit cohort analysis; terminal income replaces its cash key and split as described
above. Both income bases retain independent root `daily_occupied_capital`. Reconciliation returns
period cash only. Bundle `status` and `missing` serialize as `quality.status` and `quality.missing`:

```text
option_net_cashflow
  by_currency[currency]
    total       -> amount, status, missing
    open        -> amount, status, missing
    terminated  -> amount, status, missing
  cny_total -> currency, amount, status, missing  # root only
sell_option_win_rate
  winning_contracts, eligible_contracts, rate, status, missing
buy_option_win_rate
  winning_contracts, eligible_contracts, rate, status, missing
option_return
  by_currency[currency]
    capital_days, average_occupied_capital, rate, annualized_rate, status, missing
status
missing
```

Child metric/component statuses remain authoritative and are not replaced by the bundle status. A
bundle uses this fixed aggregation:

| Bundle evidence | Bundle `status` | Bundle `missing` |
|---|---|---|
| any owned child is `partial`, or an in-scope diagnostic makes the bundle incomplete | `partial` | sorted unique union of its child and bundle-scoped reason codes |
| the scope is proven and every child is `observed` or `not_applicable` | `observed` | empty |

`not_applicable` is a child-metric result, not a bundle or root-quality result. A proven empty scope
therefore has observed zero cash/count facts, not-applicable rates, and an `observed` bundle. Every
bundle in a successful report is exactly `observed` or `partial`.

Root `quality` covers the selected income/cash bundle and every emitted breakdown bundle.
Daily capital retains its independent evidence status. Its `status` is `partial` when any of those bundles is `partial`; it is
otherwise `observed`. `quality.missing` is the sorted unique union of all requested bundle reason
codes and relevant scoped diagnostic reason codes. Detailed event/lot context stays in
`quality.diagnostics`. A partial breakdown may therefore make root quality partial without changing
an independently observed root metric. A structurally unsafe or unproved request scope returns an
unavailable/error result and no business payload.

Each independent breakdown is a deterministically sorted list of
`{key, <metric bundle>}` objects. `key` is the opening year, opening month, account, currency, leg type,
attribution strategy, parent universe, or symbol for that breakdown. Parent-universe lists overlap
exclusive strategy lists by design and are not additive siblings.

When `include_rows=true`, `rows` contains the weighted contract-share facts consumed by the reducer.
Each row has exactly these public fields:

```text
fact_id, open_lot_id, open_event_id, terminal_event_id,
account, broker, symbol, currency, leg_type,
attribution_strategy, strategy_group_id, source_stock_lot_id,
opened_at_ms, terminal_at_ms, expiration_ymd, terminal_kind, state,
strike, multiplier, contracts,
opening_option_cash, opening_actual_fee,
terminal_option_cash, terminal_actual_fee, option_net_cashflow,
occupied_capital, capital_days,
win_eligible, win,
status, missing
```

Nullable identities, terminal fields, money, rate, and capital fields serialize as `null` when not
proven. `state` is `open`, `terminated`, or `unresolved_after_expiry`. Rows are audit projections only;
public consumers must use the already reduced bundles rather than recalculate metrics from rows.

## Public Contract

The public entry names remain:

```text
./om option-performance report
option_performance_report
/income
```

The report remains read-only. Supported public inputs are `config_key`, optional `config_path` and
`data_config`, optional `account` and `broker`, `period=mtd|ytd|month|year`, the matching selector
(`as_of_date` for MTD/YTD, `month=YYYY-MM`, or `year=YYYY`), optional `include_rows`, and `basis=terminated|cashflow|opening_cohort` (default `terminated`).
`start_date`, `end_date`, `range`, and `refresh_quotes` remain unsupported and are rejected as invalid.
`/income` accepts account plus MTD, YTD, an exact natural month, an exact natural year, or `上月`.
`include_rows` remains available to direct Tool Gateway and CLI callers but is absent from the
Bot-visible schema and fixed to `false`; Bot uses `view=summary|breakdowns|rows` with bounded pagination; only the bulk `include_rows` flag is excluded.

For Bot only, the current-message selector fence attests a closed grammar before any ledger read:

- explicit month: `YYYY-MM` or `YYYY年M月`;
- relative month: `上月`;
- bare month: `M月`, resolved to the most recent non-future occurrence relative to the frozen
  `operating_date`;
- explicit year: `YYYY` or `YYYY年`;
- the existing exact affirmative MTD/YTD cutoff forms.

The model proposes arguments; the Host compares them with the one selector authorized by the current
message. Multiple, conflicting, future, or otherwise ambiguous calendar selectors fail before the
ledger read. The Host does not translate a natural month/year into MTD/YTD. Direct Tool Gateway,
CLI, `/income`, and Control callers pass canonical `month=YYYY-MM` or `year=YYYY` and rely on the
period owner for validation.

The body declares `schema_version=option_performance.report.v4`, `basis`, and `metric_semantics`,
owned by `src.application.performance.service`. Default income, rows, breakdowns, wins and returns
use `terminal_event_time`; the return numerator is `terminated_option_net_income`. Explicit cohort
analysis keeps `option_net_cashflow`; reconciliation exposes only `period_option_net_cashflow`.
These fields do not coexist in one public response. The pure offline entry retains its existing
opening-cohort plus period-cash contract and does not adopt the public default.

`./om option-performance report --basis cashflow` and `/income [account] [period] 对账` select
reconciliation. `--basis opening_cohort` or `/income [account] [period] 开仓批次` selects batch analysis.
Reconciliation currently supports summary only; rows, symbol filters and breakdowns are rejected
instead of returning unrelated cohort details. Terminal and cohort modes retain existing pagination.
The service client requires v4 with matching basis/semantics and never substitutes an old v3 cash
result for default income. A mismatched/old service fails explicitly without local fallback.
Decision history retains its per-contract “合约期权现金结果” label.

The one shared option-performance public adapter owns error translation and reuses the existing
`AgentToolError` contract:

- an invalid or removed input is `INPUT_ERROR`;
- a ledger read failure, invalid tuple identity/deduplication, unresolved control-target graph, or
  request scope that cannot be proved safely is `READ_ERROR`;
- `READ_ERROR.details.reason_codes` is a sorted unique list containing only
  `ledger_read_failed`, `ledger_tuple_invalid`, `ledger_control_graph_invalid`, or `scope_unproven`;
- raw exception text, paths, event payloads, and partial business results are not exposed in the error
  details.

Tool Gateway, CLI, Control, Bot, and `/income` preserve that error code instead of wrapping it as
`INTERNAL_ERROR`, `TOOL_EXCEPTION`, or a successful unavailable metric. Their presentation text may
differ, but a failed framework envelope has `ok=false`, empty business `data`, and no report payload.

### Explicit loopback query service

`src.application.performance.query.option_performance_report_tool` is the canonical complete query:
request/period normalization, report time, scope, error translation and pagination. The existing
`agent_tools.materialization_impl` entry reexports the shared time context and routes consumers.
The transport does not calculate metrics or conversions. Local reports use
`ledger.api.open_performance_query_ledger_from_data_config`: `mode=ro`, `query_only=ON`, one
transaction for strict ordered events and the existing lot-identity schema guard. Reports never
initialize a database, migrate schema, recover projections or query providers. An existing initialized
empty ledger is valid; absent/incompatible tables and invalid event JSON are read failures.
SQLite may use/create WAL/SHM sidecars in a writable runtime directory; query-only is a business-state
guarantee, not a promise that arbitrary readonly filesystems can open active WAL databases.

The optional pilot serves one operator-bound generated runtime config and its configured accounts:

```bash
# Set OM_PERFORMANCE_SERVICE_TOKEN privately in both processes before these commands.
./om option-performance serve --config-key us --config-path /runtime/config.us.json --port 8766
# In a separate consumer process:
OM_PERFORMANCE_SERVICE_URL=http://127.0.0.1:8766 ./om option-performance report --config-key us --period mtd
```

The server binds only `127.0.0.1`; `--data-config` is an optional operator startup selector.
The token must be nonempty printable ASCII without whitespace. Startup validates config identity
and account authority using the existing config owner. Config, account authority and ledger path
are fixed at startup: restart explicitly after changing that binding. A token grants the full
bound configured-account scope; it is not a per-sender or tenant credential.

`POST /api/v1/option-performance/query` accepts the existing business query fields and pagination.
It rejects nonempty `config_path`/`data_config`, out-of-scope account or config_key, invalid types,
unknown fields, duplicate JSON fields and nonfinite JSON values. `year` accepts the established
integer or string form. `config_key` remains a config selector, not an extra market filter.
Authorization and configured-account validation precede ledger reads. Server time determines the
report instant; client-controlled `now_ms` is unsupported. Cursor binding, fixed report time,
source hashes and `READ_ERROR/source_changed` are canonical. The query owner returns complete
structured rows up to the requested business `limit` and all summary breakdown groups. CLI and
HTTP responses do not apply Bot display budgets or replace financial rows with text. Row/breakdown
pagination exposes the business-page `offset`, signed `page_cursor` for replaying that page, and
`next_cursor` for the next business page. Existing structured query cursors may continue with an
omitted or null `body_cursor`; old text-fragment cursors are rejected with
`INPUT_ERROR/cursor_invalidated` and require a fresh query. Query bindings and source must still
match; a cursor bound to a local custom path cannot be reused remotely.

`agent_tools/performance_presentation.py` owns Tool/Bot display budgets: 6000 UTF-8 JSON bytes
for summary data, 5000 for row/breakdown data, including metadata, duplicated breakdown rows and
both returned cursor copies. Summary display retains whole groups when they fit and offers a
`detail_query`. Large rows use the shared redacted `read_content.page_text` presenter; text fragments are display
evidence, not a replacement structured financial API. Necessary quality metadata is never
truncated; an irreducible response or unsupported body size returns an explicit read failure.
The display cursor wraps a canonical page cursor and a within-page position; replay revalidates
source, frozen report time and current local account authority before displaying more data.
Row/breakdown pages carry `schema_version` and `metric_semantics`; both participate in the canonical
source hash, so a semantic change invalidates continuation. These pages contain only the selected
terminal/cohort rows, including under a symbol filter; full-account totals are not attached.
`page_cursor` is internal to this adapter and is omitted from Tool responses. Old unwrapped Tool
cursors require a fresh query. Tool calls with no pagination/view selectors retain the existing
full structured contract; public Bot input normalization selects summary by default.

Signing uses the existing `inbound.operation_hmac_key` secret owner and shared `query_cursor`
primitives over the `infrastructure.signed_cursor` codec; its namespace and 30-minute expiry remain unchanged.
Absent signing credentials keep a complete finite page complete; a response needing continuation
has explicit partial coverage / `continuation_unavailable`, never a manufactured cursor.
Performance query/transport failures use `PerformanceQueryError`; CLI and Tool boundaries translate
the same code, message, hint and details into the established operator/Agent error contract.

The transport envelope uses `schema_version=option_performance.api.v1`, `ok`, `data`, `warnings`,
`meta`, and `error` with the existing `code`/`message`/optional `hint`/`details` contract. The financial
business body separately carries report v3 and additive period semantics. Bound paths are masked in metadata; raw exceptions,
request bodies and bearer tokens are not logged or returned. Status mapping is 400 input, 401 auth,
403 scope, 503 read failure and sanitized 500 internal failure; route/method errors are 404/405.

`OM_PERFORMANCE_SERVICE_URL` explicitly enables the CLI / Tool Gateway / Bot transport path; absent
URL retains the canonical local path, including meaningful custom paths. Service-mode overrides
fail explicitly. Bot retains Host sender/tool/market/account fences; after checking its trusted
scope it omits Host-injected filesystem selectors for this tool. Explicit Bot path inputs remain
forbidden. The `/income` Control adapter resolves its trusted runtime path through the existing
Bot config identity/freshness owner, then sends the proved config_key instead of that local path. Bot's local config validation does not grant additional server authority. Local and
server config scopes must be bound consistently by the operator.

The one client accepts an `http` loopback origin with explicit port and no path, credentials, query
or fragment. It disables proxies, redirects and retries, validates response types/version/status,
and never falls back to local ledger access or recalculation. Unavailability/timeouts become
`SERVICE_ERROR` with `service_unavailable`; malformed/version-mismatched responses become
`service_protocol_invalid`. Local canonical `READ_ERROR` reason codes remain unchanged.

The stdlib server processes one request at a time, with a 5-second connection inactivity timeout,
64-KiB request and 8-MiB response limits; clients use a 10-second network timeout. These are inactivity
limits, not a guaranteed total execution deadline. Requests returning oversized results fail
explicitly and advise pagination. Client cancellation ends delivery; an already-started readonly
calculation finishes. This local pilot adds no daemon installation, production configuration,
independent database, strong OS identity isolation or high-availability deployment. Other
capabilities and stronger isolation remain separate work units.

Owning evidence: `test_performance_query_read_only.py`, `test_performance_query_service.py`, existing
performance, Tool, CLI, Bot, schema and paging tests.

Minimal result shape:

```text
schema_version = option_performance.report.v4
basis = terminated | cashflow | opening_cohort
metric_semantics                 # binds selection and return numerator to basis
period
  kind, start_date, as_of_date, start_at_ms, end_exclusive_at_ms,
  statistic_days, reporting_timezone, freshness_status
scope
  config_key, accounts, brokers
terminated_option_net_income       # terminated only
  by_currency[currency] -> amount, status, missing
  cny_total -> currency=CNY, amount, status, missing
period_option_net_cashflow         # cashflow reconciliation only
  schema_version = period_option_net_cashflow.v1
  selection, time_policy, fee_mode, status, missing, fact_count
  by_currency[currency]
    total, gross, fees -> amount, status, missing
  cny_total -> currency=CNY, amount, status, missing
option_net_cashflow                # opening_cohort only
  by_currency
    total       -> amount, status, missing
    open        -> amount, status, missing
    terminated  -> amount, status, missing
  cny_total -> currency=CNY, amount, status, missing
sell_option_win_rate
  winning_contracts, eligible_contracts, rate, status, missing
buy_option_win_rate
  winning_contracts, eligible_contracts, rate, status, missing
option_return
  by_currency -> capital_days, average_occupied_capital, rate, annualized_rate, status, missing
daily_occupied_capital             # root only; actual overlapping holdings, not opening cohort
  by_currency -> amount, status, missing
breakdowns
  opening_years[], opening_months[], accounts[], currencies[], leg_types[],
  attribution_strategies[], parent_universes[], symbols[]
  # every item is {key, <shared metric bundle>}
quality
  status, missing, diagnostics, ledger_input_hash
coverage
  status=complete, complete_for=full_query,
  included_count=1, total_count=1, omitted_count=0
freshness
  status=current|historical, as_of
rows[]                         # exact weighted-row contract; only when include_rows=true
```

`freshness_status` is `current` only when the selected period ends at the frozen request instant. A
completed natural period or past MTD/YTD cutoff, including T-1, is `historical`. Public adapters
receive the same frozen `report_now_ms`; equal inputs and equal `report_now_ms` produce equal metric
facts across Agent, CLI, Control, Bot, and Feishu. Presentation wording may differ.

## Evidence Envelope and Bot Admission

The existing canonical `src.application.performance.service._serialize_report()` owns the top-level
`coverage` and `freshness` declarations consumed unchanged by the public materializer and Bot
evidence projection. No facade, generic projection, or Host reconstructs either declaration from
metric contents.

`coverage.status=complete` means the requested period, account, broker, and configured aggregate scope
were fully queried with no pagination or projection omission. It does not mean every metric is
observed. Missing fee, terminal, or occupied-capital evidence remains represented by the metric bundle
and root `quality`; a complete query may therefore produce a partial report.

Bot defaults to a bounded summary and does not accept the direct `include_rows` flag.
Explicit row/breakdown views use the existing page contract and requested-page coverage;
they are not full-account aggregates and do not contain period-cash totals.

`freshness.status=current` requires a current partial period and an ISO `as_of` at the frozen report
instant. Completed natural periods and past MTD/YTD cutoffs are `historical` with an ISO `as_of` at the
inclusive period end. Aggregate count fields describe one fully executed aggregate result; omitting
`has_more` avoids rendering a row-pagination banner for that aggregate. Missing or malformed source
declarations remain `unknown` in the model-visible evidence. The model must describe these gaps
without presenting unknown or historical results as current facts.

Evidence declarations remain owned by the report source and are preserved in the Bot projection.
Native final-answer admission checks result status, nonempty text, and unparsed tool protocol; it
does not semantically validate claims, coverage, or freshness. Real-model acceptance must therefore
check that the answer represents the report's scope and limitations accurately.

## Failure Behavior

- Invalid period, date, account, broker, or removed input: reject with `INPUT_ERROR` before reading the
  ledger.
- Ledger read failure, invalid tuple identity/deduplication, or a control-target graph that cannot be
  resolved safely, and a request scope that cannot be proved safely: reject with `READ_ERROR` through
  the shared public adapter; publish no business payload and do not reuse cached report output. A fact
  or diagnostic that resolves to one account/broker only affects a request whose normalized scope
  includes it.
- One request must use one materialized event tuple and its `ledger_input_hash`; concurrent later
  writes may affect the next request but must not split one report across two ledger snapshots.
- Missing actual fee: null only the affected cash-flow components, CNY total, and dependent return. Exclude only
  buy-to-close or sell-to-close win outcomes whose net-cash test needs that fee; do not exclude a
  complete expiry-without-assignment, assignment, or worthless-expiry lifecycle outcome. A complete
  independent component remains observed. If an admitted close-based outcome is excluded, its metric
  publishes the proven counts but has `rate=null` and `status=partial`.
- Missing or conflicting terminal evidence after expiration: classify the share as
  `unresolved_after_expiry`; exclude it from win-rate eligibility, retain an independently complete
  `total`, and fail closed for `open`, `terminated`, and the affected return.
- Missing exercise fee provenance: treat the affected cash and dependent return as partial; never
  substitute zero.
- An economic adjustment that makes opening time non-positive, opening later than an admitted
  terminal event, expiration earlier than the opening operating date, or a capital segment negative
  in duration: fail the whole affected opening allocation as `economic_adjust_invalid`. A
  non-conserving adjustment fails it as `economic_adjust_non_conserving`; performance must not
  reinterpret either patch or repair it during a read.
- Missing capital identity or non-positive required economic units: retain valid cash when complete,
  but return a partial/null return.
- Missing, pending, or invalid persisted cash conversion: keep independently complete native metrics,
  but publish `cny_total.amount=null` and `cny_total.status=partial`; never substitute current FX.
- Persisted conversion validation is total for JSON-compatible mappings. Malformed identity fields,
  extreme finite decimals, decimal overflow, and failed identity reconstruction become stable corrupt
  evidence reasons; they must not abort the native-currency report.
- Fee enrichment must validate a prior conversion against the prior fee cash fact before carrying its
  rate forward. Invalid prior evidence must remain fail-closed, and a valid historical business-day
  carry-forward must retain its canonical seven-day distance rule instead of being downgraded to the
  ordinary booking window.
- Strategy metadata missing or conflicting: preserve valid leg totals; make only the affected strategy
  view partial or unassigned as allowed by the deterministic defaults.
- Currency conflict between an opening lot and a lifecycle event: fail the affected economic share;
  never convert or combine currencies.
- Zero eligible contracts with complete outcome coverage: win rate is `not_applicable`, not zero
  percent. Zero eligible contracts caused by missing required outcome evidence is `partial` with a
  null rate.
- Zero capital with nonzero complete cash: return is partial/null, not infinite.
- Empty proven scope: cash and counts are observed empty/zero where mathematically defined; rates with
  no denominator are `not_applicable`; bundle and root quality are `observed`.

Reason codes and dimension rows must be stable and deterministically sorted. Quality degradation in
one resolved account, broker, currency, or strategy group must not suppress complete independent
groups. An unfiltered aggregate includes every relevant scoped degradation.

## External Consumers

All in-repository consumers must switch atomically to the new canonical fields. No consumer may derive
deleted PnL or stock cash, or derive a CNY amount other than the canonical root `cny_total`.

- The option-performance renderer, Control `/income`, Bot projection, and Tool contract use the
  canonical fields without recalculation. Terminal income is the default; reconciliation cash and
  opening-cohort analysis require explicit basis selection. The service client rejects mismatched
  schema/basis rather than interpreting old cash as income.
- `portfolio_pnl_bridge` and `portfolio_cash_bridge` are retired. Their routes and
  dedicated implementations are removed; option net cash flow is not a substitute
  for total portfolio PnL or combined assignment/stock cash. Upper-level Agents
  read OM native reports and Mino facts separately, without claiming an equivalent bridge.
- Existing evidence-import and cash-conversion maintenance commands are outside the new report
  calculation. Their public invocation may remain for ledger audit needs, but the report must not
  read their evidence repositories. Performance-only code proven unused after the cutover is deleted.
- Assigned-stock and Wheel read models remain independent and unchanged except where their callers
  currently depend on deleted performance fields.

`quote_freshness` does not load option performance or trigger report-side quote work. It remains owned
by quote or assigned-stock evidence.

## Implementation Ownership

The implementation uses four narrow owners and changes no release artifact or runtime
configuration.

1. **Canonical natural periods and facade propagation.** The existing period owner validates `month`
   and `year` without accepting `range`. Shared materializer, Tool Gateway, CLI, `/income`, Control,
   tool bindings, and Bot propagate only `period`, `as_of_date`, `month`, and `year`.
   Bot omits `include_rows`; direct facades retain it.
2. **Evidence at the canonical serializer.** `_serialize_report()` emits complete aggregate
   `coverage` and period `freshness`; public materialization and the Python Host pass them
   unchanged without synthesizing replacements.
3. **Host selector attestation and terminal receipt.** Contract preparation freezes one injectable
   `report_now_ms`, derives `reference_year` and `operating_date` in `Asia/Shanghai`, and keeps the raw
   instant Host-only. A scoped `ContextVar` supplies that instant only to option performance. The Host
   attests the current-message selector before reading and renders only allowlisted, terminal-adjacent
   receipt categories plus public `run_id`.
4. **Root CNY cash total.** The ledger projection exposes the effective cash events admitted by
   canonical full replay. The metric reducer applies their persisted conversion evidence to weighted
   cash components, and the existing renderer displays that one total without recalculation.

## Verification

Focused deterministic checks cover this contract:

- `test_performance_period.py`: canonical past/current month and year, future rejection, selector
  mismatch, a January request for canonical `month=previous-December`, and one frozen-instant
  local-midnight boundary. This owner never parses `上月`.
- `test_option_performance_agent_tool.py`: schema/normalizer propagation; canonical envelope for
  complete, partial-quality, and proven-empty aggregates; past MTD and past natural month/year produce
  historical ISO freshness; current MTD/month/year produce current freshness at the frozen instant;
  Bot rejects `include_rows` while direct tool execution still accepts it.
- Report owner tests preserve historical/current timestamps, partial coverage, explicit unknown
  metadata and proven-empty aggregates without inventing zero metrics. Host tests exercise native
  final text after these reads. Real-answer acceptance separately checks
  that the prose does not overstate scope or freshness; final reply validation is not a semantic verifier.
- Bot Host tests prove exact explicit/bare/relative month and explicit-year attestation, rejection
  of wrong, future, multiple, or conflicting selectors before a ledger read, and reuse of the frozen
  `operating_date`. Contract/scene tests prove
  `reference_year` and `operating_date` derive from one
  injected millisecond, while raw `report_now_ms` remains Host-only. One test freezes preparation
  immediately before local midnight, advances wall time past midnight before execution, and proves the
  report still uses the frozen instant. A second test
  proves the ContextVar resets after success and failure so direct or concurrent requests cannot
  inherit it. Bot Host and `/income` parser tests prove a January `上月` becomes the same canonical
  previous-December month. An expiration date outside the report phrase never authorizes a period,
  and a second period phrase is rejected. Prompt/catalog tests prove natural periods are selectable
  without restoring range. Existing runtime-context prompt-budget checks remain at or below baseline.
- Receipt tests prove public `run_id`, no private diagnostic leakage, and preservation of the actual
  model, tool, schema, budget, or cancellation terminal instead of relabeling it as an evidence failure.
- One month and one year smoke per direct facade proves CLI, `/income`, and Control selector
  propagation. Existing MTD/YTD and removed-input tests remain the regression baseline; no
  facade-by-period Cartesian suite is added.

Run focused performance/ledger/CLI/Tool/assistant tests first, then the repository-required analyze,
full test, documentation guardrail, and `git diff --check` gates. Report generation tests must remain
read-only and must not fetch quotes, write evidence, modify the ledger, or send notifications.

## Rejected Alternatives

### Patch the existing engine

Rejected because the old engine's central model is event-period activity plus valuation/PnL. Removing
fields at the serializer would retain conflicting calculations, multiple sources, and direct consumer
coupling.

### Add a second report or compatibility adapter

Rejected because a v2 module, feature flag, alias payload, or dual-read path would preserve two owners
for the same money facts and make external callers diverge.

### Translate natural periods into hidden MTD/YTD cutoffs in the Host

Rejected because the canonical period owner already validates calendar windows. Rewriting a natural
month or year in the Bot Host would duplicate business semantics, weaken facade consistency, and
conflict with the current-message cutoff authority rule.

### Invent complete coverage for option performance

Rejected because the report must declare its actual envelope. Missing source declarations remain
unknown; natural-language answers must explain the limitation and are checked in real-model acceptance.

### Build calculators per strategy

Rejected because strategies share the same four leg types. Separate CSP, CC, combination, and Wheel
calculators would duplicate cash, fee, capital, lifecycle, and partial-close rules.

### Use positions, holdings, quotes, or assigned stock as report sources

Rejected because they are snapshots or different economic domains. They cannot replace the one
current canonical event snapshot for opening cohorts and lifecycle cash.

### Expand one row per physical contract

Rejected because existing economic allocations already carry a contract weight and deterministic
cash/fee allocation. Weighted segments preserve the agreed contract-share semantics without object
explosion.

### Persist report snapshots or revisions

Rejected because one materialized event tuple and its deterministic input hash provide request
consistency and audit identity. A report table, long transaction, or schema-version workflow adds a
second owner without improving the metric.

### Defer CC+LP by labeling it unassigned

Rejected for newly confirmed combinations because CC+LP is part of the target strategy vocabulary.
Its confirmed two-event adjustment pair is a prerequisite. Historical legs without that explicit
proof still follow the deterministic `cc` / `unassigned` defaults and are never inferred.

## Risks and Open Evidence

- Historical actual-fee coverage may be incomplete, so some cash flows, returns, and close-based
  win outcomes legitimately remain partial. Lifecycle-based win counts remain
  included when their terminal evidence is complete and non-conflicting.
- Bare `M月` is deliberately resolved by the frozen `Asia/Shanghai` operating date, so a user who
  meant an older same-numbered month must provide the year. The Host rejects conflicting selectors
  instead of guessing.
- A complete aggregate coverage declaration proves execution of the requested ledger scope, not
  correctness of missing fee/lifecycle inputs. Metric quality must remain visible to the model;
  content acceptance checks whether the answer overstates it.
- Support uses `run_id` and private audit events; user-facing errors do not expose private diagnostics.

No open source-authority question remains. Any future change that would alter
metric meaning, ledger ownership, answer-admission rules, public error schema, or the Bot runtime protocol
returns to design review instead of expanding this work unit.
