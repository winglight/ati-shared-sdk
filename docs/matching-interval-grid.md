# Matching intervals preserve session identity

A certified session may contain a scheduled matching pause. Its original open,
close and date still identify one session. Availability is the ordered union of
`matchingIntervals`, not the entire envelope and not separate equity days.

`session_bar_grid` is the shared compact bar-start index. It retains O(intervals)
metadata; streaming coverage retains one byte per expected bar. Paused boundaries
must align to the requested bar size. No bars are invented during a pause. A
pause-only query retains an incomplete zero-expected session, including off-grid
observations, rather than reporting a complete empty dataset.

Coverage, source-window slicing, historical equity and entry/liquidation policy
consume the same intervals. Missing ranges cannot bridge a pause. Filled-entry
budgets retain the original source-session identity across pauses and checkpoints.
Explicit next-open execution timestamps are not silently shifted across a pause.

Continuous legacy sessions retain their previous manifest bytes, hashes and report
shape. Genuine multi-interval manifests retain canonical intervals and replay
contracts add `sessionGridSchemaVersion: session-matching-interval-grid.v1`.
Historical frozen manifests are not rewritten.

This implementation does not extend audited calendar evidence bounds. In
particular, incomplete official 2024–2025 hours must not be filled from generic
holiday dates or weekday rules. Consumer support is not calendar certification.
