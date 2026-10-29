# Frozen next-open schedule

`execution.strategyNextOpenSchedule` is an opt-in execution input for
`exact_next_open.v1`. It is shared by historical Backtest/Simulation and the
canonical pending entry/exit lifecycle. Absent input preserves old serialized
requests and order behavior. Optimized prepared replay rejects this input;
the full shared replay supports it.

The version is `strategy-next-open-schedule.v1`. The immutable JSON contains
`scheduleId`, timezone-aware `startTime`/`endTime`, `symbols`, and sorted
`closures`. Each closure has `symbol`, timezone-aware `startTime`/`endTime`,
and `evidenceRef`. Intervals must be nonoverlapping and nonadjacent per symbol;
combine adjacent closures before freezing. The schedule must cover the replay
window. Up to 20,000 explicit intervals are accepted. There is no implicit CME,
holiday, weekend, DST, or observed-row inference in this model.

An expected open exactly at a declared closure start is resolved to its end.
An expected clock inside a closure, outside the schedule scope, or a duplicate
binding fails. An unlisted boundary stays unchanged. The order still requires
the exact resolved quote: a missing reopen causes the existing entry expiry or
technical exit failure. Prices are taken exclusively from that actual bar,
with existing slippage, fees, position ownership and partial-fill rules.

The frozen schedule is part of native execution identity. Its canonical JSON
SHA-256 and the original/resolved clocks are saved in pending metadata and
emitted as `NEXT_OPEN_SCHEDULE` observations by historical replay. Entry-count
reservation uses the resolved fill day. Signals without an exact clock retain
their legacy semantics; the schedule does not invent a contract for them.

The caller must review calendar provenance before freezing. `evidenceRef` is a
reference, not server certification of the source's contents. A list of regular
maintenance closures is not a complete holiday calendar. Missing exceptional
closures remain failures rather than being skipped using future observed data.
Never inject a schedule into an already frozen request or overwrite an old
failed result. Create a new technical revision/run with its own execution hash.

Regression: BBE72's 2025-04-29 20:55 UTC MNQ 5m bar ends at 21:00 UTC, the
maintenance boundary. The next observed open is 22:00 UTC. A bounded declared
closure `[21:00,22:00)` resolves that order without using future prices. The
old request still fails. Local fixtures demonstrate this case; they do not
certify completion of the original annual production run.
