# Historical structural entry geometry (opt-in)

Add to historical execution only:

```json
{"strategyEntryGeometry":{"schemaVersion":"strategy-entry-geometry.v1","invalidGeometryPolicy":"skip_before_fill"}}
```

Both Backtest and Simulation models validate this contract. It requires `next_bar_open`, a market entry, and the signal's existing `exact_next_open.v1` metadata. The existing exact-open lifecycle expires a missing scheduled open; this policy never substitutes a later bar or its close. Defaults and requests without this field retain legacy fill-then-protect economics.

Supported EE shape: exactly one enabled `hard_stop.reference_price` risk-layer rule and one enabled `take_profit.reference_price` profit-layer rule, with no additional enabled rules. This describes strategy protection, not account Risk. Validate the effective EE and canonical source EE with `strategy_execution.validate_strategy_entry_geometry_ee` at admission. Session restrictions remain independent execution policies.

Pending source references are deep-copied at submission. Before a lifecycle FILLED event, the shared historical owner computes adverse slippage from the observed open, binds the structural stop with its offset ticks, and uses the same instrument tick normalization as EE for both stop and target. Long entries require `stop < actual entry < target`; short entries require `target < actual entry < stop`. Equality is rejected. No execution-bar high, low, close or future observation contributes to the check.

Malformed/missing references, unusable zero stops, conflicting side/symbol/effective-stop identities, unsupported order types and unsupported EE shapes fail closed. A rejected lifecycle event has a `strategy_entry_geometry_*` reason, plus finite observed price evidence when available. The native trace records an ORDER_TERMINAL rejection, not a FILL. Standalone historical order projections retain the rejection reason and evidence. Pending budget/portfolio reservations are released without an entry fill, fee, position, trade or filled-entry count.

The contract does not change live trading, account Risk, normal EE rules or fee accounting. Successful entries continue through the ordinary shared economic owner. Existing fixed-reference target behavior is preserved when the contract is absent.
