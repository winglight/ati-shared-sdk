# OHL run-local compilation and finite clock continuation

## Scope

Baseline: SDK `9ca319a679fb6908cf9cf87c99687b46a4f899a3`, Cloud
`fc1daf5cb3cfaaea217a4b57aea50f024857c132`. This preserves their interval fast
path, HAR additions and bounded-memory continuation fixes. No scientific
parameters, original source windows, source freshness, calendar, 252-slot state,
EMA initialization, fees, quantity, Risk or EE change.

The online worker's CPU stack and deployed code digest were unavailable. Offline
profiles identify redundant compilation and full static-prefix computation in
the actual ordinary native loop; they do not identify the exact online share
of CPU, remote I/O or storage. Online speedup remains to be verified after a
separately authorized update. No deployments or research runs were made.

## Changes and limits

- An explicit `computation_plan_scope` owns a bounded, thread-safe cache for one
  worker attempt. Internal read-only formula and state-machine consumers borrow
  plans. Public compiler calls retain their independent mutable return values.
- Keys include a lossless, bounded configuration snapshot and relevant compiler,
  language, operator/catalog identities and available-feature validation context.
  Custom objects, custom compilers/registries, unsupported graphs and failed
  compilations bypass caching. Mutation cannot reuse an old key.
- Shared hard limits: 8 entries, 16 MiB owned retained structures and 32,768 AST
  nodes (16,384 per entry). No bars, computed features, economic state or source
  references are cached. Compilers' transient workspace is not part of the cap.
- The cache closes and empties on success, exception and cancellation. Nested
  attempts are isolated. A late `to_thread` completion cannot repopulate a
  closed cache; a retry begins empty. It is not persisted or shared across runs.
- The shared `finite_clock_formula_history` proves only built-in, always-on
  boolean/string clock formulas with finite fixed lags, composed through aliases.
  Arithmetic, functions, recursive indicators, calendar windows, external inputs
  and row-index dependence are rejected. The original AST is unchanged.
- Cloud still reads and validates the full fresh source. Only a continuing
  economic session may omit irrelevant clock recomputation before the ASOF
  predecessor plus its complete dependency suffix. The checkpoint's count keeps
  the actual current source-window index origin. No raw history cache is added.
- Initial state-machine priming remains complete. EMA/general/unknown plans keep
  the original full prefix. Unusual row types, inherited quality sidecars and
  normalization-risk timestamps/numbers also retain the full path. Errors and
  staged checkpoint failure behavior are preserved.

## Measured complete-path comparisons

[Raw measurements](ohl_run_local_reuse_20261022.json). Separate processes, same
canonical `wf-e8ad6b9e4d` v1, identical deterministic data. Default timing uses
neither tracemalloc nor cProfile. Retrieval/persistence are fixture adapters,
not production network calls. Nested layer times must not be added.

- Full 2025 ordinary native replay: 106 default virtual windows, original 460-day
  reads, 9,360 synthetic rows, 4,000 score rows, 585 cash sessions. Wall
  **197.442 -> 32.650 s** (6.05x); process CPU **197.388 -> 32.634 s**. RSS
  high-water **194.83 -> 201.74 MiB**. This is not an online 6x promise.
- All **30,145,595 output bytes match**, including source requests, preparation
  contexts, every signal, Risk/EE transitions, ledger, cash/equity and machine
  checkpoints. Both have 315 initial history days, 252 valid slots, 102 fixture
  trades and 596 non-null signals. SHA256:
  `38f2052de36387b55962ac29bc17de8554226c9b54ece5b97fe4080e5f00f957`.
- Formula compiler: **954 calls / 89.607 s -> 1 / 0.070 s**. Source adapter
  **68.110 -> 3.443 s**, largely from avoiding repeated state-machine planning;
  fixture transport itself **0.130 -> 0.199 s**. Static prefix **75.441 -> 5.611 s**;
  preparation **117.325 -> 15.244 s**. Per-bar workflow **10.694 -> 12.245 s**
  (not an improvement). Max prefix page stays 4,096 rows.
- A separate three-chunk cProfile diagnostic attributed 3.084 of 3.639 seconds
  in the unoptimized source adapter to repeated state-machine compilation. This
  is CPU inside the adapter, not proof of slow remote transport.
- Dense history: 131,072 warmup rows and four ten-score-bar native chunks.
  Total wall **98.799 -> 47.415 s**, CPU **98.746 -> 47.382 s**, RSS
  **272.87 -> 280.53 MiB**. First/cold chunk **47.734 -> 43.599 s**;
  continuations **15.521/16.359/15.094 -> 0.578/0.577/0.566 s**. Full context
  and ledger hashes match on every chunk. All original source rows are freshly
  retrieved; continuation computes 12 necessary rows rather than all 131k rows.
  This dense short fixture alone is not a 252-session admission test.
- Separate allocation diagnostic, 8,192 history rows/four chunks, tracemalloc:
  Python peaks **44.022/29.537/29.552/29.567 ->
  48.808/14.590/14.603/14.616 MiB**. Cache adds about 4.8 MiB to the cold peak
  but halves continuation peak. Final traced retention after scope exit
  **5.125 -> 4.979 MiB**; RSS **208.90 -> 213.43 MiB**. All hashes match.
  Traced durations are not throughput measurements.

## Verification and reproduction

Cache tests cover configuration/catalog/registry/language/context mutation,
thread handoff, concurrent and nested attempts, all caps, exceptions and late
completion after cancellation. Finite-suffix tests cover composed lags, moving
source origins, corrected freshly read data, exact indices/context, quality
metadata, overflow/custom-value fallbacks, EMA and failure/cancel/restart.
Final targeted SDK suite: **539 passed** (formula, cache, finite proof, computation
replay, prepared replay and stateful warmup). Additional window/planning suite:
**119 passed**. Trading direct consumer: **7 passed**. Cloud warmup/prefix/source/
signal plus new scope/suffix tests: **92 passed**. Cloud broad runner/empty-tail:
**191 passed, 3 existing failures**, reproduced with the unmodified baseline:
`test_load_persisted_running_backtest_reconciles_worker_ownership[False-failed-True]`,
`test_worker_pool_dispatch_waits_for_database_terminal_state_once`, and
`test_stateful_precompute_keeps_rolling_window_ahead_of_state_machine`. A separate
SDK `test_effective_plan_rejects_blocked_spec_ownership_preview` failure also
reproduces unchanged against baseline. No complete repository-suite pass is
claimed. Cache lifetime tests include fresh retry scopes and late thread completion
after cancellation; source correction and moving-origin tests compare entire
preparation contexts, not only signals.

Use the same saved workflow and consumer dependencies. Do not submit research.
The benchmark scripts support an unmodified baseline SDK without the cache.

```bash
PYTHONPATH=/baseline-sdk/src:/baseline-cloud/backend/src python benchmarks/benchmark_ohl_native_cpu.py canonical.json --label baseline --output baseline.json --artifacts baseline-output
PYTHONPATH=/candidate-sdk/src:/candidate-cloud/backend/src python benchmarks/benchmark_ohl_native_cpu.py canonical.json --label candidate --output candidate.json --artifacts candidate-output
cmp baseline-output/baseline-output.json candidate-output/candidate-output.json
# Cloud script, separate process and matching paths for each version:
python scripts/benchmarks/benchmark_ohl_continuation_cpu.py canonical.json --rows 131072 --chunks 4 --output dense.json
# Optional allocation check, not throughput:
python scripts/benchmarks/benchmark_ohl_continuation_cpu.py canonical.json --rows 8192 --chunks 4 --trace --output memory.json
```

## Activation boundary

This change requires both the SDK and Cloud runner integration. Build the
Strategy Studio worker image with the new Cloud source and the new SDK via the
existing `ati_shared_sdk` named context. Also update/recreate
`cloud-strategy-studio-service` when separately authorized. Service source mounts
do not update a separately launched `STRATEGY_STUDIO_WORKER_IMAGE`. No changes to
frontend, trading services, resource budgets or security configuration are needed.
Main-branch commits do not establish the deployed worker digest. The original
first warmup and full source reads remain; remote I/O and cold start can still
matter. Do not claim a complete online fix until original-configuration replay
on the intended runtime version is observed.
