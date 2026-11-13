# Source session entry limit (BUG-715 engineering component)

`execution.strategySessionEntryLimit` is an explicit opt-in source constraint.
It is independent of legacy `strategyEntryCountLimit` (local-date count) and
account Risk `daily_trade_limit`. Existing requests serialize unchanged.

The `strategy-session-entry-limit.v1` policy pins instrument, Chicago ETH
profile, calendar version/evidence hash, complete session windows and matching
intervals, and `maxFilledEntriesPerSession`. The existing audited CME calendar
owner verifies the rows. Its date labels mean Chicago 17:00 session groupings,
not exchange holiday settlement trade dates. Counters do not reset at UTC or
Chicago midnight or at an intraday matching pause.

Native replay reserves capacity separately in daily and session ledgers,
records only an actually applied positive-quantity entry fill, and releases
unfilled capacity on cancellation/rejection. The ledger deduplicates repeated/partial fills of one order, but native entry
execution presently produces whole fills only; ledger unit coverage is not
end-to-end partial-fill support. Exits never consume entry capacity. Snapshots pin the policy
hash; changing/removing it across replay chunks is rejected. Restoring an old
checkpoint does not retroactively infer missing source counts.

Version 1 supports single-position market next-open entries only. Close fills,
limit entries and portfolio-capacity mode are explicitly unsupported. Capacity
and matching-session membership are rechecked before native fill mutations.

## Verified boundaries and remaining work

Tests use synthetic bars and the actual SDK historical replay loop; the compact
cash-equity prepared-report harness is adapted at the native-loop boundary to
MNQ clocks/point value. This is not public MNQ ingestion or production E2E.
The prepared-report entrypoint deliberately rejects this new execution field
until it has a supported source-calendar ingestion contract.

This component does not finish BUG-715. It does not modify the original R02,
silently delete generic Risk rules, infer a source contract from free text, or
start research. Source-to-runtime compilation/readback must still bind the
original one-contract/no-pyramiding/40-point/2R/CME-ETH contract.
The audited CME calendar owner currently proves only 2019-05-06 through 2023;
the general exact-session preparation path still rejects historical multi-interval
pauses. It is invalid to shorten the authorized 2019–2025 DEV window, flatten
pause intervals, or claim this partial implementation makes that Audit ready.
Full interval-aware preparation and 2024–2025 calendar evidence remain explicit
prerequisites. No holdout data is accessed by these tests.
