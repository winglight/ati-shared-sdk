# Source scoring calendar (BUG718 candidate)

`SourceScoreCalendar` is an observer only. It never filters bars, submits orders,
liquidates, changes the account, or grants data access.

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
