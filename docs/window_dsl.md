# Window DSL evaluation and history

`window_dsl.v3` uses the same shared evaluator for Studio, Report and Trading.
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

For `value_when(condition, value, n)` with a statically positive integer `n`,
the selected value is strictly historical (at least `n` rows old). The condition
and occurrence arguments still include current-row dependencies. Zero, omitted
or dynamic occurrences conservatively retain current-row value dependencies.
An insufficient number of matches returns `None` as before.

Unbounded-prefix functions `bars_since`, `value_when` and `cumulative_count`
require the complete source prefix, including when used in transitions, exports
or store operations. Their checkpoints retain that prefix; ordinary fixed-lag
recurrences continue retaining only their finite cached tail. The evaluator
skips cached window rows, but existing prefix-function matching still scans
history. This preserves correctness, not constant-time or constant-space claims.

Checkpoints use `state_checkpoint.v2` and the versioned `window_values.v1` container encoding for history, machine variables and store payloads.
Tuples, lists, Decimal values and dictionary key types round-trip through JSON without changing
runtime comparisons or indexing. Every container is encoded to avoid collisions
with user dictionaries that resemble a type marker. Missing/invalid encodings
require replay from the fixed source origin, never silent coercion or reset.
