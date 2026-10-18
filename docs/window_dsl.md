# Window DSL evaluation and history

`window_dsl.v2` uses the same shared evaluator for Studio, Report and Trading.
The `windows` JSON object is a declaration map, not an execution sequence.
Canonical JSON serialization and object-key permutations must preserve results.

The compiler orders current-row dependencies deterministically. A current-row
dependency cycle is rejected with `window_dependency_cycle`. Function callees
are not data dependencies; a value with the same spelling remains a reference.
Runtime literals and the `parameters` namespace retain their existing priority.

Strictly historical references (`shift(x, k)` and `x[-k]` for positive `k`)
do not introduce current-row edges. Rolling windows include the current row.
Finite dependency chains propagate their full raw-input history requirement,
including references used in transitions, assignments, exports and store
operations. Machine variables and other explicit evaluation scopes shadow row
columns as before.

Historical recursive windows remain legal. Their initial state must start at
the canonical, fixed source origin; the finite retained checkpoint tail is not
an equivalent independent warmup period. `requires_full_history` (reported as
`windowRequiresFixedOrigin`) describes this initialization requirement. Once started,
the versioned state-machine checkpoint retains evaluated window values as well
as their input columns, and only new rows are evaluated. This preserves lagged
recurrences across batch boundaries without accumulating the complete prefix.

The window runtime version participates in the checkpoint configuration hash.
An older raw-row-only checkpoint requires replay from the original source
origin. Strategy formulas, fees, Risk, EE, calendar and economic parameters are
unchanged. Source digests and research semantic digests must distinguish this
runtime from earlier evidence; a code update does not certify deployed versions
or retroactively validate prior research results.

This change does not redefine the existing unbounded-prefix functions
`bars_since`, `value_when` or `cumulative_count`, nor claim that finite history
alone is sufficient to restart arbitrary stateful expressions.
