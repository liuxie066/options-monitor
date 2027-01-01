你永远叫我棒棒的liuxie。
Work only on the authorized local task. Preserve unrelated changes. No production,
broker, notification, secret, ledger or service operations. Commit/push/release require
separate explicit authorization. Report missing evidence honestly.

Before proposing or revising an OM design:
1. Read the evidence rules and relevant catalog in [docs/INDEX.md](docs/INDEX.md) to find
   active topic docs and owners. Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (the sole
   project architecture doc): overall layers and hard rules, unified invocation and
   dependency constraints, plus affected responsibility/workflow sections, keeping implemented
   baseline, target design, and gaps distinct. Check matching entries in
   [LESSONS.md](LESSONS.md) by topic against current contracts and code so stale lessons
   never override facts.
2. Read the active requirements/business contracts for every affected domain (not the whole
   doc tree)—for example, product scope [docs/PRODUCT_ARCHITECTURE.md](docs/PRODUCT_ARCHITECTURE.md),
   shared reuse/APIs [docs/API_INDEX.md](docs/API_INDEX.md), opening strategy
   [docs/candidate_strategy.md](docs/candidate_strategy.md), Wheel
   [docs/WHEEL_STRATEGY_PRD.md](docs/WHEEL_STRATEGY_PRD.md), position advice
   [docs/CLOSE_ADVICE_CONTRACT.md](docs/CLOSE_ADVICE_CONTRACT.md), ledger
   [docs/LEDGER_ARCHITECTURE.md](docs/LEDGER_ARCHITECTURE.md), and CLI
   integration/notifications or other areas via [docs/INDEX.md](docs/INDEX.md).
3. Cross-check relevant live call chains and tests; briefly state basis, reuse, and
   architecture conformance or deviations, calling out gaps/conflicts explicitly (historical
   proposals do not override active contracts). Design reviews check this consistency while
   forming independent judgment before checking [LESSONS.md](LESSONS.md). When an authorized
   implementation changes the architecture, update the affected sections of
   [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) in the same change; pure proposals or
   read-only discussions do not rewrite it. Do not add extra mandatory reports, approvals,
   or full-repo reads.

Before implementation, check matching entries in [LESSONS.md](LESSONS.md) against current
contracts and code. At design closeout, rework, or bug fixes, assess reusable lessons per
[LESSONS.md](LESSONS.md); read-only sessions return candidates without writing.
