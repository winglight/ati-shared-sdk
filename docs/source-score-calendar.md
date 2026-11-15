# Source scoring dates

`SourceScoreCalendar` is an observer only. It never filters bars, submits orders,
liquidates, changes the account, or grants data access.

## Current research contract: observed dates (v2)

Freeze a selection-only packet before replay, without reading the full planning
envelope or a sealed/holdout window:

- `schemaVersion: source-score-calendar.v2`
- `coverageBasis: OBSERVED_TIMESTAMPS`
- `observationStatus: DEFERRED_TO_REPLAY`
- `datasetKey`, explicit reporting `timezone`, and authorized DEVELOPMENT
  `window: {startTime,endTime}`
- optional historical `sourceIdentity` metadata; no calendar/profile identity gate
- no `sessions`, `coverage`, expected-bar counts, or completeness assertions

The canonical packet hash still binds the trusted owner, scoring contract and
history binding. A self-computed hash never grants read authority. Actual native
reads must retain their own content, scope and checkpoint checks.

Every actual replay bar feeds the observer with its actual open, close and
post-bar equity. O(observed days) state groups by the opening label in the
reporting timezone. Missing dates are absent, not manufactured holidays or
zero-return days. Trading session filters and flat deadlines remain separate
unchanged strategy rules.

The `source-session-evidence.v2` report is `OBSERVED`, with
`session: OBSERVED_LOCAL_DAY`. Completeness, missing-session counts, expected-bar
counts and exchange-calendar identity are unknown (`null`), never true or zero.
Returns are between consecutive observed day last-closes inside the score
window. They may span unobserved dates and must not be labelled complete exchange
sessions. Annualization assumptions belong to the consumer and must be explicit.
Window MTM accounting and lifecycle records remain unchanged.

`assert_closed_gap` v2 describes only a bounded gap at the actual replay frontier:
`noObservedBars: true`, `noTradingExpected: null`. It is not proof the exchange
was closed. Native sequential replay supplies the actual next bar; no future bar
or synthetic boundary price is created. Checkpoints and reports are validated
against the accepted packet/contract and actual clocks.

The observer records the first actual scored opening and its preceding observed
close in `scoreBoundary`. Checkpoint restoration validates the historical score
baseline against that evidence, not against the replay frontier after later bars.
Realtime gap assertions still require the current last close. Old v1 static
calendar checkpoints keep their original validation; an earlier v2 checkpoint
without boundary evidence must be rerun rather than guessing a historical gap.

## Actual development-day planning projection

`observed_market_coverage(..., include_day_projection=True, timezone_name=...)`
reads only the supplied, independently authorized window. It returns
`datasetDays[datasetKey]` separately for each dataset, never a cross-source
intersection/completeness claim. Each nonempty usable day has its real first/last
labels, last bar end and observed count. The compatibility `sessionOpen` and
`sessionClose` names mean these actual observation bounds, NOT exchange sessions
or executable strategy deadlines. Unknown publication, late revision or closes
beyond the authorized endpoint do not become usable planning dates; their counts
are reported as `unknownDayObservationBars`. No calendar/profile lookup occurs.
Cloud must select its explicitly bound primary dataset and must not use this
API to scan a sealed planning envelope.

## Legacy v1 reference (existing frozen packets only)

The following contract is retained unchanged for old v1 hashes/checkpoints; it
is not the admission policy for new observed-date research.

## Bind before reads

The Cloud owner must verify the R04 source packet and bind its canonical hash in
`SourceScoringContract.sourceCalendarHash` and the server-owned prefix authority.
`sourceScoreCalendar` uses the existing packet:

- schemaVersion `source-score-calendar.v1`
- datasetKey, session `ETH`, timezone returned by exact session profile
- window `{startTime,endTime}` within frozen authorized DEVELOPMENT input
- sourceIdentity `{sourceDatasetVersions,sourceManifestHashes}`
- sessions from provider (including matchingIntervals)
- coverage: the single source provider coverage row

The existing CME ETH profile displays America/New_York, while original Pine
entry gating remains America/Chicago. Do not rewrite a provider timezone. The
shared audited calendar validator independently verifies schedule/version/hash,
pauses, counts, source identity and coverage bounds; no weekday inference.
The native owner must also bind datasetKey to its request symbol/timeframe.
A self-computed packet hash is NOT permission or report authentication.

## Native calls

Construct `SourceScoreCalendar(scoring, packet, expected_calendar_hash=..., history_binding=...)`.
For **every actual prefix and scored bar**, call
`observe(opened=bar_open, closed=actual_bar_close, equity=post_bar_actual_mtm)`.
Missing prefix bars alter indicators and carried positions: `report()` requires
all compact grid counts, including prefix and partial edge grids, to reconcile.
It rejects missing bars or entirely skipped sessions rather than reporting
apparently complete score dates.

Persist `snapshot()` only at chunk boundaries, alongside source accounting and
scoring. Restore with `SourceScoreCalendar.restore(snapshot, scoring, packet,
expected_calendar_hash=..., history_binding=...)`; owner must cross-check the
restored last close/equity against native source accounting. Memory is bounded
by frozen sessions (maximum 10,000), not replay-bar count.

`assert_closed_gap(a,b)` proves no matching interval intersects a bounded gap.
It supports actual closed weekends or exchange pauses, not missing data during
scheduled trading. For a scoring boundary in that gap, the caller can retain
the last real close's mark/equity and explicit markObservedAt. Never shift the
score start to the next open and erase the gap PnL or invent a boundary bar.

## Report and Gate

Place `report()` under `sourceSessionEvidence`. It contains exact session-close
observations and complete close-to-close `sessionReturnObservations`; the first
partial interval and terminal partial session are separately labelled, never
counted as a full return day. Missing/reordered days are not bridged. No 252
annualization occurs in this module. Complete-period Sharpe/bootstrap consumers
must use only these returns, never all observed date segments. Total window
Pnl/DD/CAGR remain independent full-window MTM metrics.

`validate_session_evidence(evidence, accepted_scoring, accepted_calendar,
expected_calendar_hash=accepted_hash, history_binding=accepted_binding)` rebuilds
the native checkpoint and evidence for Gate. Expected inputs must come from the
accepted native request and frozen artifact trust chain, NOT self-declared hashes
in an uploaded report. This does not authenticate arbitrary external reports.

Tests use the actual audited 2019 CME schedule including its 15-minute matching
pause: no schedule mocking or fabricated holiday provenance. No deployment,
external study execution, or holdout access was performed.

