# Native execution feedback v1

`source.execution_feedback` is an opt-in feature source for native historical
Backtest and its ordinary Simulation adapter. Its config is exactly
`{"version":"execution_feedback.v1"}`. The workflow must use
`workflowConfig.stateful=true` and `evaluationMode="stateful_bar"`.

The source emits a normal `feature_set` row on the exact primary symbol and
UTC timestamp with:

- `entryFillRefs`: distinct immutable feature refs from the incremental batch
- `entryFillSequence`: a monotonic first-positive-entry order watermark

An empty verified batch is `[]`. An absent provider, malformed snapshot, different
scope, wrong clock, vectorized evaluation, cached/precomputed dependent node,
conditional/disabled consumer, or partial graph evaluation fails closed. Merge
with market feature rows using `feature.row_merge`; maintain consumed refs in the
existing checkpointable `feature.state_machine`. This is not a second strategy
engine and does not impose a new execution eligibility policy.

## Incremental context at a direct feedback merge

A `feature.row_merge` directly connected to the actual execution-feedback source
has one current-decision row. Another input may be an incremental state-machine
envelope that prepends its previous crossover-context row. Only in this direct
feedback merge does the engine remove that explicitly annotated
`meta.incrementalReplayContextRows` prefix. Every removed row must have the same
symbol and a valid timestamp strictly before the verified decision boundary.
The remaining rows still pass the unchanged exact symbol/timestamp and row-count
merge checks. Unannotated history, invalid context counts, missing clocks, and
current/future rows mislabeled as context fail closed. No old feedback rows are
invented. The merged envelope resets the context count to zero so the downstream
state machine processes its current row exactly once. Other row merges retain
their existing behavior; there is no new workflow config or merge policy.

## Immutable signal provenance

Set `signal.metadata.executionFeedbackRef` at signal creation to a stable,
nonempty UTF-8 string of at most 512 characters. It identifies the feature's
birth/version, not a reusable storage slot or cropped bar index. SDK does not
interpret the value or derive it from the current selected feature. The ref is
side-independent when a strategy defines consumption that way.

Use `execution_feedback_ref_from_signal(signal)` before an opted-in entry can be
applied. Carry this one explicit field through the pending order's original
signal; do not infer a ref from unrelated metadata or current position.

## Execution-owner API

Construct `ExecutionFeedbackScope(runtime_mode, run_id, workflow_hash, symbol,
timeframe, source_identity)`. Bind the run, full normalized workflow/config hash,
instrument, primary timeframe, frozen data source and execution origin. Compute
`execution_feedback_workflow_hash(workflow)` once at admission.

Construct `ExecutionFeedbackLedger(scope, max_pending_receipts=4096)` and, for
each decision bar B:

1. Call `begin_bar(bar_index, timestamp)` before **any** fills on B. This returns
   an immutable `ExecutionFeedbackSnapshot` containing queued receipts from
   earlier observed bars. Re-reading an uncommitted boundary returns that same
   snapshot.
2. After an accepted positive entry has actually been applied, call
   `record_applied_entry(order_id, execution_feedback_ref, quantity, timestamp,
   *, entry=True, symbol=None, side="long", event_id=None, entry_intent_id=None,
   scope=None, observed_at=None)`. A submitted order, approval, lifecycle FILLED
   event, touch, or old open position does not establish application.
3. Inject the typed snapshot under inputs `executionFeedbackSnapshot`, and the
   actual current primary bar under inputs `bar`, overriding user strategy inputs.
   Native trusted replay passes `__executionFeedbackWorkflowHash__` as a private
   host-injected variable. Untrusted/direct runs cannot use that hash shortcut;
   they independently hash the workflow. Serialized dictionaries and config
   values are never feedback providers.
4. Call `commit_bar(bar_index)` only after the **entire** workflow evaluation
   succeeds. Never commit on source read or failed evaluation. A retry must retain
   the same snapshot, queued receipts, and coherent feature checkpoints.

Every receipt observed on B is first visible on B+1, including next-bar-open
fills applied before B's workflow evaluation and fills applied at B's close.
Explicit observation indices govern visibility; fill timestamps alone do not.
Later observation of an older fill is likewise deferred to the next decision
bar. `observed_at` records observation time; a late report can supply it explicitly.

First positive entry is deduplicated by scoped logical order. Further partials
and duplicate reports do not produce additional first-fill receipts. Conflicting
order/ref/side/intent or event bindings fail closed. Distinct real entry orders
may share a ref, whose row value is deduplicated. Close/exit/cancellation does
not delete confirmed facts. Only queued incremental receipts are projected;
projection cost never scans the full fill history. The pending queue is bounded
and overflow fails explicitly rather than dropping receipts.

## Support and checkpoint limits

Capability ID: `source.execution_feedback@execution_feedback.v1`.
Trading/live/paper, prepared/report replays, and Simulation compatibility/overlay
adapters remain unsupported unless their real admission path supplies this
contract. Catalog registration is not a claim of deployment support.

Market-only geometry machines can still be primed by native feature warmup.
Feedback-dependent usage machines cannot be primed with synthetic no-fill history.
Keep the graph split or restore a matching coherent execution checkpoint.

V1 supports the native session's in-memory cross-chunk continuation and complete
replay from the same frozen origin after a process retry. This ledger is **not** a
durable economic checkpoint API. Do not separately restore feature consumption
and reset the journal, pending orders, positions, or economic state.

## Release and adapter checks

Deploy the matching shared SDK, Cloud API and native Backtest/ordinary Simulation
workers together. The Cloud admission capability set includes this source only
for those verified adapters. Trading Strategy Spec/Report services must take the
matching admission guards; executable SPEC export and live/paper import remain
unsupported. Registration or a successful local graph validation is not a claim
of an installed worker version or a successful native research result.

The production regression uses a synthetic forty-slot Body-region graph with
market-only geometry, incremental actual-fill usage and selection separated. It
covers current-row context projection, warmup, same-bar protective exit, zero-fill
rejection, cancellation/retry and continuous versus chunked replay. Region logic
remains a workflow; there is no strategy-specific implementation in the source.
