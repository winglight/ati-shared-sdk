# Registered Pine ATR and OBV

Use the shared computation catalog in both ATI Strategy Studio and ATI Trading System. Workflows select registered implementations and parameters; they must not describe RMA or cumulative-volume algorithms in expressions/state machines.

## `pine_atr@1.0.0`

Inputs: `high`, `low`, `close`, `timestamp` bound to real anchor-bar fields. Parameter: positive integer `length` (default14). Output port `value` (default alias `pineAtr14`). Available through `feature.indicator_pack` or `feature.computation_transform`, using their respective `bar.*` or `source.*` references.

This is explicit opt-in Pine `ta.atr` arithmetic: first TR is high−low, later TR includes the previous actual close even after weekend/session gaps; first ATR is the mean of the first `length` actual TR observations, then Wilder RMA. The existing `atr@1.0.0` remains unchanged, including its gap-aware legacy behavior. No automatic workflow or frozen-result migration occurs.

The registered kernel reuses only the generic `PineAtrState` reducer. It does not activate any source-specific trading contract, account behavior, order quantity or exit rule.

## `obv@1.0.0`

Inputs: `source` (default `bar.close`), `volume`, `timestamp`. No parameters. Output `value` (default alias `obv`). The first observed bar is zero; thereafter add current volume for an increased close, subtract it for a decreased close, and add zero for equal closes. The zero origin matches a signed-volume cumulative series; it is not an assumed initial traded volume.

Use registered `sma@1.0.0` with `inputs.source=feature.<obvAlias>` and `length=20` for a 20-bar OBV average. Do not expand the averaging algorithm in the workflow.

## State, clocks and validity

Both are origin-dependent recursive series. Replay uses an admitted fixed input origin and owner-managed checkpoints; starting a rolling slice from a new origin is not equal historical evidence. Catalog metadata declares this dependency, not a provider/calendar authorization requirement. No new dates, bars, prices or missing-volume values are fabricated.

Batch and continuation use the same reducer. State is bounded, partitioned by symbol/timeframe, and atomically committed only after an entire valid chunk. Timestamps must match anchor rows and increase in UTC (including DST transitions). Explicit open-bar flags, invalid OHLC/nonfinite values, invalid/negative volume, conflicting partitions and damaged checkpoints are rejected. Empty chunks do not advance state. The computation executor may return its ordinary overlapping context suffix; consumers deduplicate by the existing owner cursor, not by altering indicator state.

Select `pine_atr` only when the source requires this gap-preserving rule. VWAP session anchoring and actual order/exit policies are separate contracts, not inferred by either indicator.

## Designer defaults and execution identity

The computation catalog's `defaultInstance` follows `preferredNodeType`.
Consumers creating a particular supported node use
`defaultInstancesByNodeType[nodeType]`: `indicator_pack.v3` uses `bar.*` and
`computation_transform.v1` uses `source.*`. The underlying definition defaults
remain unchanged; namespaces are still strictly validated by the compiler.
Prompt/catalog adapters may request `get_computation_catalog(node_type=...)` for
one node; only compatible defaults are returned and `defaultNodeType` identifies
that view. Explicit port restrictions remain enforced.

The public catalog `fingerprint` hashes its complete presentation payload.
`executionFingerprint` hashes the original executable catalog projection before
the designer defaults are added. The native compiler/cache use that original
projection, preserving existing plan/checkpoint identities for this UI-only
change. Real executable definition/default/history/metadata changes still change
the execution fingerprint. Custom catalog getters retain their existing call and
fingerprint contract. No stored checkpoint or frozen result is rewritten.
