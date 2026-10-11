# Versioned logarithms and market-state indicators

This is the developer contract for the new SDK implementation, not a deployment
announcement or a trading recommendation. Research defaults are `n=120`, `q=8`,
`lag=3`, `scales=[8,12,20,30]`. They are not approved production parameters. The
existing directionality/volatility `market_regime.py` feature is a separate API.

## Versions and authoritative discovery

- Indicator contract: `regime_indicators.v1`
- Implementations: `variance_ratio_population_v1@1.0.0`,
  `autocorrelation_common_mean_v1@1.0.0`, `hurst_dfa1_returns_v1@1.0.0`
- Shared return definition: `log_close_difference_v1`
- Numeric policy: `regime_numeric_policy_v1`
- Runtime: `regime_runtime.v1`; checkpoint format: `regime_runtime_state.v1`
- Safe-log definition: `safe_ln_v1`; expressions using the extension carry
  `formula_safe_log.v1`; the existing `feature_formula.v2` language and
  `feature_formula@2.0.0` computation implementation remain supported
- SDK package version: `0.1.0`; save the actual source commit or build manifest
  separately. The package version alone does not identify an uncommitted build

The authoritative computation discovery entry point is
`INDICATOR_REGISTRY.catalog()`. Each definition exposes input/output ports,
strict parameter metadata, defaults, history, availability, numeric policy and
resource limits. `dataConfigSchema` is `REGIME_DATA_CONFIG_INPUT_SCHEMA`, whose
alternatives are the strict resolved `REGIME_DATA_CONFIG_SCHEMA` and the explicit
source-binding recipe. `frameSchema` is `REGIME_FRAME_SCHEMA`; both are backed by
runtime validation. Formula discovery uses `list_formula_feature_functions()` and
`get_formula_feature_dsl_contract()`. Unknown indicator versions fail compilation;
there is no fallback to the newest version. The compiler continues to resolve
registered kernels generically, rather than branching on these indicator names.
New regime kernels require `indicator_pack.v3` or `computation_transform.v1`;
legacy v2 packs must be migrated before adding them. Explicit `dataConfig` and
both value/evidence outputs are required. Kernel conditions must be `always`;
apply optional filters downstream to preserve uninterrupted causal computation.
The registry declares `inputOrderPolicy="preserve_event_stream"`, so the workflow
passes original event order to these kernels instead of sorting away evidence of
late or conflicting bars. Ordinary legacy input-order behavior is unchanged.

Direct mathematical helpers also accept aliases `vr`, `variance_ratio`, `acf`,
`autocorrelation`, and `hurst_dfa1`. Use canonical names and explicit versions in
computation nodes. A semantic parameter SHA-256 includes the canonical name,
algorithm/contract/return versions, normalized parameters and data configuration.
JSON key order and mathematical-helper aliases do not change it. The build commit
is deliberately not part of this semantic hash. Distinct ETH/RTH, calendar/data
versions, adjustments, session policies or numeric policies cannot share state.

## Safe natural logarithm and shared returns

`ln(x)` and `log(x)` have exactly one numeric argument and both mean natural log.
Finite positive binary64 values produce finite numbers; `ln(1)` is the valid value
zero. Null produces null with `missing_input`; zero/negative input has
`domain_error`; NaN/infinity or an unrepresentable numeric input has
`non_finite_input`; an arithmetic failure has `numeric_failure`. Neither epsilon,
absolute value, zero replacement nor clipping is used. Static strings/booleans,
invalid arity, unknown fields, future references and unsafe AST forms are rejected
at compilation. Malformed runtime types are rejected by typed input validation;
they are not silently coerced. Ordinary numeric data-domain failures are per-row
quality results and do not abort the batch.

`ln(close)[-1]` reads the previous completed log result, with the source dependency
and availability shifted accordingly. It needs two price positions. Nested and
transitive history of safe-log expressions is included in the 10,000-position
budget. The whitelist still excludes arbitrary calls, attribute traversal,
imports, filesystem and network access.

For adjacent trusted closes, the indicators share the following return:

```text
r[t] = ln(P[t]) - ln(P[t-1])
delta = P[t] - P[t-1]
if -0.5 * P[t-1] <= delta <= P[t-1]:
    r[t] = log1p(delta / P[t-1])
else:
    r[t] = log(P[t]) - log(P[t-1])
```

Both prices must be finite and positive. The close-price difference cannot
overflow because both operands are positive finite numbers; the selected
relative-difference branch is bounded. The fallback avoids an overflowing or
underflowing price quotient. In particular, `P0=2**60`, `P1=P0+2**8` retains the
nonzero `log1p(2**-52)` return. A bad price clears the previous close: `[100,0,110]`
produces three null returns, with `insufficient_history`, `non_positive_price`,
and `previous_price_invalid`, respectively. The last price becomes a new baseline.

The public helper is `stable_log_return(previous, current)`; the three indicator
kernels use it through `RegimeRuntime`. It is not a new standalone formula/indicator
name. Ordinary user expressions such as `ln(close)-ln(close[-1])` or
`ln(close/close[-1])` remain exactly those expressions. They are never silently
rewritten into the stable-return path and should not be substituted for it in
precision-sensitive return calculations.

## Fixed mathematics

Let `r[1..N]` be the current contiguous complete return window, oldest first.
Every mean below is an arithmetic mean of precisely the stated samples.

### Population overlapping variance ratio

```text
M = N-q+1
R[i] = sum(r[i-q+1 .. i]), i=q..N
mu_r = sum(r)/N
mu_R = sum(R)/M
v1 = sum((r-mu_r)**2)/N
vq = sum((R-mu_R)**2)/M
VR = vq/(q*v1)
```

Both variances have `ddof=0`; aggregate returns are centered on their own mean.
There is no finite-sample correction, significance statistic, p-value or confidence
interval. `v1=0` is null/`zero_variance`; `vq=0` and `v1>0` gives valid zero. With
`q=1`, a nonconstant window gives one. For `[0,0,0,4]`, `N=4`, `q=2`, the result is
`16/27`. Evidence contains `q` and `aggregateN`; at the default valid window,
`aggregateN=113`.

### Full-window-mean autocorrelation

```text
mu = sum(r)/N
ACF = sum((r[i]-mu)*(r[i-lag]-mu), i=lag+1..N) /
      sum((r[i]-mu)**2, i=1..N)
```

The mean and denominator use all N returns. There is no `N/(N-lag)` correction
and no pair-window Pearson correlation. A zero denominator is null/
`zero_variance`. `[1,2,3,4]` gives `0.25` at lag 1 and `-0.3` at lag 2. Evidence
contains `lag` and `pairN`; the default valid window has `pairN=117`.

### Returns DFA1 slope

1. Form `Y[j]=sum(r[i]-mean(r), i=1..j)` for the complete N-return window
2. For each configured scale s, set `m=floor(N/s)`. Use m nonoverlapping
   forward segments and m reverse-origin segments, each in ascending time order
3. Zero-based forward starts are `0,s,...,(m-1)*s`; reverse starts are
   `N-s,N-2*s,...,N-m*s`. When s divides N, retain duplicate forward/reverse
   segments and the required `2*m` count
4. Fit an independent intercept plus linear local-index trend in each segment.
   `MSE=explicit residual squared sum/s`, never `/ (s-2)`
5. `F(s)=sqrt(sum(segment MSE)/(2*m))`: average squares before taking the root
6. Regress `ln(F(s))` on `ln(s)` using an intercept and equal weights across
   **every** configured scale. The slope is `hurstDfa1`

No second differencing, price-level integration, segment-count weighting, dropped
scales, R/S estimator or DFA-order change is permitted. A missing/invalid scale
invalidates the slope; nonfinite or nonpositive fluctuations yield
`invalid_fluctuation`. A constant return window is `zero_variance`. Finite slopes
outside `[0,1]` are kept and carry `slope_outside_unit_interval`. R² is null when
the log-fluctuation total squared deviation is exactly zero; it is otherwise
unclipped. R² below 0.8 produces the advisory `low_fit_r_squared` warning, with no
automatic quality gate. These short-window slopes are not proof of long memory.

Evidence retains `scaleCount`, each scale's `segmentsPerDirection`, `segmentCount`
and physical-unit `fluctuation`, plus `rSquared` and warnings. The internal
segmentation primitive additionally exposes starts and segment MSEs for testing.

## Frozen binary64 numeric policy

`regime_numeric_policy_v1` is fully specified in
`regime_indicators.NUMERIC_POLICY_DEFINITION`:

- Reductions use `math.fsum`; prefixes and moving aggregate sums use Neumaier
  compensation. There is no cumulative incremental-statistic drift across bars
- Subtract the first return, scale by the largest absolute difference, and then
  subtract the complete normalized-window mean. If opposite-sign extreme values
  overflow the first subtraction, divide each input and the origin by the
  maximum input magnitude before differencing and centering
- Variances and DFA residuals use explicit nonnegative squares, not subtraction
  of nearly equal second moments. There is no negative-residual epsilon repair
- Exact representable constant inputs are degenerate. There is no absolute
  small-return cutoff; nonconstant tiny variation is preserved by normalization
- DFA constructs a compensated normalized profile. A normalized F(s) is reliable
  only if `F(s) > 64 * ulp(1.0) * max(abs(normalized_profile))`. The floor is a
  rejection threshold and is never added to F(s)
- Reported F(s) is rescaled into return units and must itself be finite and
  positive. Underflow or overflow of this reported value invalidates the slope
- DFA OLS uses log normalized fluctuations. Omitting their common log-scale
  offset leaves the slope and R² invariant and avoids cancellation for tiny
  returns. The final slope must be finite; no slope/R² clipping occurs

General numeric acceptance is `abs(actual-expected) <= 1e-10 + 1e-8*abs(expected)`.
Tiny-real-return fixtures use explicit ULP/relative tolerances, so an incorrect
zero cannot pass an absolute-tolerance test. Null locations, statuses, reasons,
counts, versions and times require exact equality. Bitwise floating equality
across unrelated CPUs or math libraries is not required.

## Strict parameters and history

All counts must be Python/JSON integers, not booleans or float pseudo-integers.
Unknown fields, unsupported enum values, future versions and requests beyond the
published bounds fail with a machine-readable code and parameter path.

- `n`: 4 through `9999-lagBars`; defaults to 120
- `lagBars`: 0 through 9995; defaults to 0, subject to the combined history bound
- VR `q`: 1 through `n-1`; defaults to 8. Thus at least two aggregates exist
- ACF `lag`: 1 through `n-2`; defaults to 3. This is distinct from `lagBars`
- DFA `scales`: 4 through 16 strictly increasing, distinct integers; every s is
  at least 4 and `floor(n/s)>=4`. Defaults are `[8,12,20,30]`. There is no `order`
  parameter. Some small n values cannot support any legal four-scale DFA design
- `sessionBoundary`: `reset` (default) or explicitly requested `carry`
- `unexpectedGapPolicy`: only `reset`
- `numericPolicy`: only `regime_numeric_policy_v1`

A valid uninterrupted n-return window requires n+1 trusted prices. Shifting the
completed output by d positions requires n+1+d positions; their sum must not exceed
10,000. At default d=0 the first valid output is at the 121st price, zero-based
index 120. With d=2 it is at price 123. Resets also purge pending lagged outputs;
no previous segment's valid value may leak through after a break.

## Explicit data identity and causal rows

Supply `dataConfig` explicitly and replace any example fixture values with the
actual provenance. For a fully resolved identity, required nonempty strings are `symbol`, `priceField`,
`timeframe`, `session`, `timezone`, `calendarId`, `calendarVersion`,
`adjustmentMethod`, `dataVersion`, plus at least one of `contract` or
`continuousContractMethod`. Version one supports only `priceField="close"`,
`session="ETH"` or `"RTH"`, and a valid IANA timezone. Optional fields are
`timestampLabel` (`end` by default or `start`), `snapshotMode` (`point_in_time` by
default or `retrospective`), and positive integer `periodSeconds`. Non-`none`
adjustment methods require `adjustmentVersion` and timezone-aware
`adjustmentRevisionAvailableAt`. Unknown data configuration fields are rejected. The narrow explicit frozen-source
binding alternative is described below; it resolves to this same complete identity
before constructing a runtime.

Each row must provide:

- A timezone-aware resolved `barEnd` or `end`. An end-labelled `timestamp` may
  supply this only when `timestampLabel="end"`. Start-labelled input must also
  supply `start`/`timestamp` strictly before its explicitly resolved end
- At least one of `closed`, `is_closed`, `isClosed`, with **every supplied closure
  field** exactly true. Conflicting aliases do not override a provisional marker.
  Closure is read from original bars, not legacy executor normalization
- A timezone-aware `availableAt` no earlier than the end. Optional
  `revisionAvailableAt` and configured adjustment availability can only move
  effective availability later
- A nonempty `sessionId` and either explicit calendar-resolved
  `expectedPreviousEnd` or a nonnegative gap-free integer `sequence`
- A close, with optional event identity and revision fields. `eventId` defaults
  to the resolved bar end; `revisionVersion` defaults to configured dataVersion

The adapter must resolve exchange-calendar adjacency upstream. `periodSeconds`
alone is not a trading calendar. No fixed-hour, holiday, weekend, DST or early-close
heuristics run in this runtime. Explicit null `expectedPreviousEnd` establishes a
baseline; it never proves adjacency to an existing previous price. A reset session
can begin with a null predecessor or a restarted sequence. Carrying across a
session requires actual adjacency evidence. If both continuity fields are supplied,
both must be consistent with the previous accepted event.

The caller may pass `decision_time` to `push`, or an aligned `decision_times`
iterable to `run`. Direct `push` without a decision defaults to the event
availability. The registered computation adapter instead uses each row
`decisionTime` if supplied, otherwise the resolved bar end; an explicitly invalid
decision is not silently replaced. Retrospective and point-in-time clock domains
must use separate computation nodes. An input/revision available after that decision is null/
`not_yet_available` and does not advance the trusted stream. Open, unavailable or
unprovable rows never generate a current valid value. When the subsequent accepted
row shows a missing predecessor, the chain resets. Output availability is the
maximum of relevant input, prior-price, revision and lagged-output availability;
multi-timeframe selection must additionally require `availableAt<=decisionTime`.

`reset` breaks the return window at each new session; the current trusted price
starts the next baseline. `carry` includes the adjacent cross-session return.
Bad prices, unexplained gaps, conflicting duplicates, unresolved ordering, and
unadjusted splits/rolls break continuity. No zero filling, forward filling or
compression of bad samples is allowed. Identical current-event retransmission is
idempotent; previously processed cached events do not advance state. Historical
revision events raise `replay_required` before live-state mutation. Invalidate the
affected cache, preserve old evidence and replay from a compatible source snapshot.
Retrospective adjusted/revised data must be labelled `snapshotMode="retrospective"`.

## Provider-frame adaptation and retrospective research

`regime_market_data.adapt_regime_market_rows(rows, data_config,
session_boundary="reset")` is the registered adapter's provider-frame bridge,
version `regime_market_data_bridge.v1`. Its optional `regimeSource` sidecar has
schema `studio_regime_source.v1`. Bare OHLCV receives no invented session,
closure, continuity or point-in-time proof; already-resolved frames retain the
strict explicit-row contract. Adaptation copies one row per event without
sorting, dropping, filling or renumbering. A conflicting source identity,
calendar end, predecessor or contract makes that row invalid, rather than
silently rebinding requested provenance.

Frozen provider snapshots can be used only with an explicit retrospective
interpretation unless their source actually proves historical availability.
In retrospective mode the operative clock is the calendar-resolved close, tagged
`availabilityBasis="logical_bar_close_retrospective_snapshot"` and `actualPIT=false`.
Completion is bounded by the persisted beginning of snapshot selection,
`referenceSelectionStartedAt`; a bar ending afterward is rejected. Original
publication/revision clocks are retained as `sourceAvailableAt` and
`sourceRevisionAvailableAt`, not reused as this retrospective logical join clock.
This permits labelled retrospective calculations; it does **not** certify the
chosen historical prices or adjustments were known at their original bar closes.

Evidence retains source/view dataset versions and manifest hashes,
`snapshotObservedAt`, `referencePreparedAt`, `referenceSelectionStartedAt`,
`adjustmentObservedAt`, source clocks, `sourceIdentityPinned`,
`regimeSourceVersion` and bridge version when supplied. Point-in-time
mode requires explicit source clocks and `actualPIT=true` source attestation;
a later frozen snapshot alone fails with `point_in_time_provenance_unavailable`.
No ETH minute-session calendar is invented. Exact session-profile/calendar and
provider limitations remain part of the reader's contract, not a numerical-kernel
promise. Undeclared adjustment or contract provenance must be repaired upstream,
not bypassed with synthetic sequence numbers or a relabelled data configuration.

When the reader supplies `sessionExpectedBarCount`, compare it with required history
before running a reset-per-session study. A session with fewer than
`n+1+lagBars` selected bars cannot produce a first valid result. The default n=120
can therefore be incompatible with a short session or coarse timeframe even when
its integer parameter validation succeeds. `session_warmup_unreachable` and
`sessionWarmupBudget` preserve this condition in evidence; a warning is not
authorization to change the window or carry policy. Multi-timeframe joins must wait for the complete
higher-timeframe bar and its actual declared availability.

### Explicit frozen-source binding

In a computation node, an explicit alternative to a pinned complete `dataConfig`
is exactly this three-field recipe:

```json
{"binding":"source_manifest.v1","snapshotMode":"retrospective","session":"RTH"}
```

`regime_source_binding.validate_regime_data_input` checks this closed input schema;
`resolve_regime_data_input` resolves it solely against the already acquired rows'
`studio_regime_source.v1` sidecars. Every row must carry the same complete frozen
identity with matching retrospective/RTH semantics. Empty frames, missing source
identity and mixed identities fail with `source_binding_unavailable` or
`source_binding_mismatch`; malformed recipes give `source_binding_invalid`.
There is no "latest" fetch, dynamic source replacement, ETH fallback or inference
from a symbol alone. A pinned full identity never silently becomes a binding.

The runtime, semantic parameter hashes and shared cache use the **resolved** full
identity, including the frozen data version. Evidence additionally retains the
requested `sourceBinding` recipe and its separate `sourceBindingHash`, so the
resolution can be audited. Replay/checkpoint recovery still requires the same
resolved source identity; a matching recipe alone does not make changed data
compatible. The direct `RegimeRuntime` constructor accepts resolved full identities,
not recipes; binding is an explicit computation-adapter step.

## Per-position evidence and recovery

Keep one output position per row, including nulls and valid zeroes. Primary status
is `warmup`, `valid` or `invalid`. `returnInput` is separate from the rolling
indicator status. `validN` counts the current candidate's contiguous return suffix,
never lifetime arrivals; `requiredN` and `requiredBars` state the complete target.
Primary reason ordering is:

```text
non_finite_input > non_positive_price > previous_price_invalid > missing_input
> discontinuity_reset > insufficient_history > zero_variance
> invalid_fluctuation > numeric_failure
```

All contributing reasons remain in `reasons`; specific calendar, closure,
availability or reset details are also retained. Null/invalid values must never be
interpreted by downstream filtering as satisfying an inequality.

Indicator evidence includes value/status/reasons, counts, `definitionVersion`,
`algorithmVersion`, `implementationVersion`, `contractVersion`, `runtimeVersion`,
`sdkVersion`, `numericPolicy`, normalized `parameters`, `parameterHash`, full
`dataConfig`, `dataVersion`, `snapshotMode`, `barEnd`, `sourceBarEnd`, `availableAt`,
`lagBars` and return-input diagnostics. VR, ACF and DFA add their stated diagnostics.
Retain the build SHA/manifest alongside this per-row evidence in experiment exports.

`run` invokes the same `push` path as incremental execution. Related computations
share one return deque for a matching data/continuity/numeric identity. Independent
symbols, contracts, timeframes or identities need independent runtime instances.
A checkpoint includes version identifiers, config/parameter hashes, data identity,
previous price and availability/invalidity, bounded return and lag buffers,
window-statistic mode, current session/contract, revision version, last event and
fingerprint, bounded duplicate identities, last output and processed count. It is
JSON-safe and carries a SHA-256 integrity check. Window statistics are recomputed
from the retained window, so there are no hidden long-lived incremental moments.

Restore validates state/runtime/return versions, complete semantic configuration,
parameter hashes, data identity, integrity and state shape before mutating live
state. Incompatibility is an explicit `checkpoint_incompatible` error; corruption
is `invalid_checkpoint`. Replay rather than silently upgrading a checkpoint. The
hash is an accidental-corruption check, not an authentication signature for
untrusted input. A different SDK build is compatible only if all relevant
versioned semantics really remain identical; save build provenance independently.

## Registry-driven computation example

The example below exercises registered kernels, compilation and actual execution.
The sample `dataConfig` is synthetic and must not be used as production provenance.
The default instance is for editor/discovery use; explicitly set the dataConfig.

```python
from copy import deepcopy
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.strategy_semantics.regime_indicators import REGIME_NAMES
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor

data = {
    "symbol": "DEMO", "contract": "SYNTHETIC", "priceField": "close",
    "timeframe": "1m", "session": "ETH", "timezone": "UTC",
    "calendarId": "demo-calendar", "calendarVersion": "v1",
    "adjustmentMethod": "none", "dataVersion": "demo-v1",
    "timestampLabel": "end", "snapshotMode": "point_in_time",
}
items = []
for name in REGIME_NAMES:
    item = deepcopy(INDICATOR_REGISTRY.resolve(name, "1.0.0").definition.default_instance())
    item["parameters"]["dataConfig"] = data
    items.append(item)
config = {"version": "indicator_pack.v3", "computations": items}
plan = ComputationCompiler().compile(config)
# closed_rows must satisfy the explicit row contract above
result = ComputationExecutor().execute(plan, closed_rows, variables={}, node_config=config)
# result.feature_rows includes varianceRatio, autocorrelation, hurstDfa1
# and varianceRatioEvidence, autocorrelationEvidence, hurstDfa1Evidence
```

Do not precompute substitute feature columns and call that node/MCP integration.
The Cloud research adapter must use the same registry/compiler/executor and export
its actual evidence. The SDK example and local tests do not prove a deployed MCP
route works. The existing `execution.risk` schema mismatch and simulation ownership
issues remain separate online research dependencies; this implementation does not
bypass validation, invent ownership, or claim those dependencies were repaired.

## Four-group sample comparability

`compare_regime_filters(feature_rows, evidence_fields, signal_groups)` accepts
actual computation evidence and four explicitly supplied, aligned Boolean masks:
`baseline`, `vr_acf`, `dfa`, `combined`. It does not choose economic thresholds or
inspect trade returns. Supply evidence fields for **all** compared filters. A bar
is commonly eligible only when every selected field has `status="valid"`, a
non-null value, and valid aware `availableAt` no later than the row decision time.
The decision is `decisionTime`, falling back to `barEnd` or `end`; an absent or
invalid aware decision time is a request error. Missing evidence availability is
`missing_availability`; later availability is `not_yet_available`. Input slicing,
sessions, causal closure and output lag are established upstream.

Every group's mask, including the main baseline, is intersected with this common
eligibility mask. The raw unfiltered baseline is retained solely as a supplementary
count. The helper reports total bars, common eligible bars, excluded bars,
per-reason exclusions, the mask and actual signal counts by group. Reason counts
may overlap and are not required to sum to the excluded-bar total. Failing evidence
fields or malformed/unaligned/non-Boolean masks are request errors. Establishing
this comparison contract makes no claim about returns or which filter is better.

## Runtime complexity and performance evidence

For fixed indicator count J, window N, scale count K, and T incoming bars:

- Stable return conversion is O(1) per accepted bar
- VR uses one compensated rolling aggregate construction per candidate window,
  O(N), including the `q=N-1` boundary; there is no nested O(N*q) aggregation
- ACF is O(N) per complete candidate window
- DFA recomputes only the bounded current window, O(N*K) per complete update;
  each scale visits at most 2*N profile positions
- Runtime window extraction, validation and availability reductions are O(J*N).
  Warmup also scans its currently retained candidate window. Warmup through N
  prices therefore costs O(J*N²) in N; this is a finite startup cost, not a
  history-growing O(T²) hot path. After warmup each new bar's cost is bounded by
  configured N and K, independently of lifetime arrivals
- Persistent return and duplicate caches are O(N+max(d)). Lag evidence adds
  O(sum((d_i+1)*(1+K_i))) including each indicator's scale diagnostics and metadata.
  Thus a blanket O(N+K) claim for all output-lag settings would be misleading
- Mathematical temporary storage is O(N+K), with per-scale arrays reclaimed
  between scales. For fixed configuration the streaming runtime retains no
  complete input/output history. Full batch `run` and executor exports deliberately
  retain T outputs, which adds O(T*J*K) evidence storage; stream/persist outputs if
  this materialization is inappropriate

Run the reproducible benchmark from the SDK root:

```sh
PYTHONPATH=../deps:src python3 tools/benchmark_regime_indicators.py \
  --output docs/regime_benchmark_20261010.json
```

It measures the default three-indicator configuration, N=9,999 with 16 scales,
and the separate VR upper q=9,998 boundary. Upper cases run 32 warmed updates **in
addition to** the first valid output, so total input is N+33 prices; default uses
1,000 warmed updates. It reports warmup independently, first-valid latency,
p50/p95/p99 warmed push latency, throughput, isolated-process RSS, checkpoint
creation/serialization/JSON parse+restore, and exact next-push recovery equality.
Imports, source generation, input hashing and result checks are excluded from push
timers. RSS includes interpreter/imports and recovery allocations and is not a
retained-object-size estimate. Timings are single-threaded, with seed, package,
machine, CPU-affinity/cgroup, source/input hashes and data policy recorded. A source
edit during a run invalidates its build-specific acceptance flag.

The baseline is the real `ComputationExecutor` with an empty computation pack.
For default and maximum N cases, an enabled real executor runs all three registered
kernels with their full evidence outputs over identical input rows. Separate
processes use identical imports and thread settings; input hashes must match.
Disabled batches run five times; the expensive enabled cold batch runs once, so
its observed time is not a tail-latency estimate. The report compares elapsed time,
throughput and process peak RSS, including full evidence materialization.

These like-for-like batch comparisons are separate from streaming push latency;
a batch duration must not be subtracted from individual push time. They do not
establish pre-change versus post-change executor regressions. Run the existing
legacy suite and a controlled clean-build comparison for that claim. Thirty-two
upper-limit streaming samples cannot support a production tail-latency SLA.

Measured values are stored in `regime_benchmark_20261010.json`. An approved latency,
throughput or memory budget has **not** been supplied. Performance acceptance is
`pending_developer_review`, distinct from the mathematical/runtime assertions,
contract tests, deployment verification and online research-dependency acceptance.

### Measured development snapshot, 10 October 2026

The checked-in report began at 12:15:14 UTC on an Intel Xeon Platinum 8573C shared
host, Python 3.12.14, one sequential worker, with the documented thread limits.
All recorded source hashes were unchanged across the final run and were verified
against disk after completion. Values below are observations, not release budgets.

| Streaming case | Warmup push time | Warmed updates | p50 / p95 / p99 per push | Warmed bars/s | Process peak RSS |
| --- | ---: | ---: | ---: | ---: | ---: |
| N=120, q=8, lag=3, four scales | 0.106 s | 1,000 | 1.19 / 2.44 / 4.01 ms | 722.34 | 92.00 MiB |
| N=9,999, q=8, lag=3, 16 scales | 91.67 s | 32 | 130.64 / 195.34 / 224.96 ms | 7.16 | 130.57 MiB |
| N=9,999, q=9,998, VR only | 30.84 s | 32 | 8.30 / 9.83 / 11.85 ms | 115.63 | 129.45 MiB |

The first valid update is measured separately: the rows above exclude it from
warmed-update percentiles. Recovery after JSON round-trip produced exactly equal
next-bar output in all three cases. Median JSON-parse-plus-restore times were
2.22 ms, 112.39 ms and 172.11 ms respectively. RSS includes process/import and
recovery allocations, not solely mathematical buffers.

| Actual executor batch | Input bars | Enabled cold batch | Empty-pack median | Enabled / empty-pack peak RSS |
| --- | ---: | ---: | ---: | ---: |
| Default three indicators | 1,121 | 1.494 s | 11.46 ms | 103.62 / 93.53 MiB |
| Maximum N and 16 scales | 10,032 | 132.855 s | 127.07 ms | 310.05 / 107.16 MiB |

Enabled timings include the full warmup and evidence materialization; each is one
observed batch. Empty-pack medians use five repetitions. Matching input checksums
are recorded in `batchComparisons`. Shared-host variation and output materialization
mean batch and streaming rates are distinct observations. They do not justify a
production tail-latency promise or a no-regression claim about the old SDK.

Report SHA-256:
`5263d515651e1f554f410c9f9cafb50f1f66758b1fa026a565b14e5abad0d4f8`.
The canonical sorted source-file/SHA-256 manifest digest is
`24136551279d153a5a181f9ea20ccb48ab52d576e3d82f7c2b09d3c034a1d73a`.

## Reproducible correctness checks

Run from the SDK root:

```sh
PYTHONPATH=../deps:src python3 -m pytest -q \
  tests/test_regime_indicators_math.py tests/test_regime_log_formula.py \
  tests/test_regime_runtime.py tests/test_regime_computation_integration.py
PYTHONPATH=../deps:src python3 tools/reference_regime_indicators.py
PYTHONPATH=../deps:src python3 tools/verify_regime_goldens.py
```

`tests/fixtures/regime_golden_v1.json` supplies raw price and return fixtures;
`tests/fixtures/regime_expected_v1.json` stores independently generated expected
values and their source-fixture checksum. The reference uses exact `Fraction`
statistics/segment OLS and 70-digit `Decimal` log fitting, without importing the
production numerical kernel. `verify_regime_goldens.py` reports maximum absolute
and relative errors; the measured report is `regime_golden_verification.json`.
The latter is correctness evidence, separate from the timing report. Tiny log
returns additionally have explicit ULP tests; neither report alone replaces the
causality, reset, replay, source-version, filter-evidence and legacy regressions.

The exact alternating-return DFA fixture has N=120 and scales 8,12,20,30. Its
F(s)² values are respectively `5/21`, `35/143`, `33/133`, `224/899`, with total
segment counts 30,20,12,8. The internal N=11 scales 4/5 fixture tests nondivisible
reverse segmentation but is intentionally invalid at the public four-scale API.
Statistical sanity checks use fixed-seed ensembles and broad stated intervals,
not a claim that a single finite white-noise window must have VR=1 or H=0.5.

The measured benchmark ran on the Python/package environment recorded in its
JSON (Python 3.12.14 in this execution environment). Repository support for Python
3.11 is not evidence that this particular benchmark was run on Python 3.11.
