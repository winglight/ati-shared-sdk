# No-overnight Strategy Risk constraint

`no_overnight_positions` is an optional, independent Risk rule. It does not add an EE exit rule, rewrite strategy entries, turn ETH into RTH, or remove account/asset/research hard limits. Existing specs without the rule are unchanged.

## Authoritative V3 shape

```json
{
  "schemaVersion": "strategy-risk-overlay.v3",
  "rules": [{
    "ruleId": "no-overnight",
    "ruleType": "no_overnight_positions",
    "subjectScope": "position_group",
    "phase": "continuous",
    "action": "block",
    "hardConstraint": true,
    "enabled": true,
    "params": {
      "noEntryBeforeCloseMinutes": 5,
      "forceCloseBeforeCloseMinutes": 1
    }
  }]
}
```

Both offsets must be finite, nonnegative numbers, with `noEntryBeforeCloseMinutes >= forceCloseBeforeCloseMinutes`. The enabled switch belongs on the rule, never in params. An omitted switch means enabled for an existing rule; absence of the entire rule or `enabled: false` means no strategy no-overnight constraint. The compiled runtime rule lives in `position` and is supported in both `preEntry` and `position` evaluation. Live and historical consumers must check admission as well as existing positions, including pending entries near the cutoff.

## Calendar contract

The runtime supplies timezone-aware exchange-session rows. The selected exchange calendar determines RTH versus ETH, holidays, DST, early closes and sessions crossing midnight. Neither the rule nor the shared library guesses recurring UTC or local close times.

```json
[{
  "symbol": "MNQ",
  "sessionOpen": "2026-07-05T18:00:00-04:00",
  "sessionClose": "2026-07-06T17:00:00-04:00",
  "startTime": "2026-07-06T00:00:00Z"
}]
```

`startTime` is the provider's daily bar/session label, not the intraday session open. It defaults to sessionOpen when omitted. `symbol` is optional for an already single-symbol calendar and required at evaluation when the rows are symbol-specific. Rows must have nonoverlapping sessions and unique labels within each symbol. Naive timestamps, missing calendars, unknown symbols and invalid rows fail closed with reason codes. Additional provenance fields may be carried beside the calendar.

`evaluate_runtime_risk_rule` receives `runtime_context.sessionWindows` (or `noOvernightSessionWindows`/`researchSessionWindows`). It also accepts a context `execution` with `noOvernightSessionWindows` or `researchSessionWindows`. Calendar evidence is deliberately not read from strategy signal fields. Adapters own its provenance, coverage and freshness.

For `scope="position"`, pass actual `runtime_context.positionEntry` (or `entryTimestamp`) so a position surviving a restart remains attached to its original session. For a known-flat admission evaluated through the position group, pass `hasOpenPosition: false`. Missing entry evidence for an existing/unknown position blocks and requests flattening. For actual pre-entry checks, use `scope="preEntry"`.

A missing/invalid calendar blocks new exposure. An unsafe live position returns `decision="block"`, `action="flatten"`, an explicit `reasonCode`, and `metrics.evaluated`. The live adapter remains responsible for cancellation, idempotent order submission, retries and continuous/scheduled observation, including when no signal or tick arrives.

## Shared historical helpers

`common.session_risk` provides:

- `no_overnight_rule_params(risk_spec)`: extract enabled V3 or grouped runtime rules and aggregate each offset by maximum. Disabled enclosing runtime specs and disabled rows do not activate the constraint. Account/research hard limits must still be intersected separately
- `SessionCalendar(rows, symbol=...)`: validated calendar snapshot reusable across bars
- `session_entry_time(rows, timestamp, timeframe, at_close=False, no_entry_before_close_minutes=0, force_close_before_close_minutes=0, symbol=None)`: actual admissible entry time or None; daily labels map to actual session open/close
- `historical_session_liquidation(rows, bar, timeframe, position_entry, force_close_before_close_minutes=0, symbol=None)`: causal fill or None; failures raise `SessionPolicyError` with a stable `.code`

The base helpers default to zero offsets so legacy frozen research hard limits retain their existing exact-session-close behavior. `common.risk_runtime.historical_no_overnight_positions_exit` applies new-rule defaults (5/1) and delegates to the same price semantics.

Historical results contain `timestamp`, `price`, `sessionOpen`, `sessionClose`, `forceCloseCutoff` and `priceSource`. A bar ending exactly at the cutoff may supply its close. A bar straddling the cutoff may only supply its earlier open, provided it is not before position entry or session open. Later bars, next-session bars, missing/nonfinite prices and unavailable entry-session evidence raise rather than manufacture a timely liquidation. A daily bar spanning the cutoff therefore cannot use its future daily close. Consumers must surface that error and stop the invalid historical run.

Strategy merge boundaries must preserve the most restrictive active no-overnight policy across sources. Disabling a task-level copy cannot deactivate an enabled workflow rule, and neither can relax independent hard limits.
