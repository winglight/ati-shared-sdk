# OHL interval-formula CPU reduction, 2026-10-22

## Scope and evidence boundary

The unchanged saved `wf-e8ad6b9e4d` v1 MNQ OHL graph has 64 clock
computations. Fifty-nine encode 585 cash sessions as unions of half-open
literal timestamp-string ranges. The existing object-array evaluator compared
all bounds with every row, repeatedly for each bounded static-prefix page.

This patch recognizes only pure same-source `x >= 'a' and x < 'b'` unions,
merges overlapping/adjacent lexical ranges, and bisects those ranges per row.
It does **not** parse dates, infer calendars, change the canonical AST or its
fingerprint, cache rows, or change the DSL. Exact built-in strings/None only;
custom/numeric values and unsupported ASTs retain normal fallback. Quality-aware
formulas still use the scalar evaluator and preserve their evidence.

Live progress establishes slow execution, but no worker stack, CPU/I/O profile,
or per-run deployed SDK digest was available. The numbers below are measured
**offline native-path synthetic fixtures**, not proof of a specific online
bottleneck or a promise of an online speedup. No live data requests, research
submissions, worker restarts, deployments, or resource changes were made.

## Measured comparison

Baseline SDK `25790ca7893610f112ee82bdee71261d8f05eca7` (includes HAR),
Cloud `fc1daf5cb3cfaaea217a4b57aea50f024857c132` (includes the earlier bounded
warmup, chunk-lifetime and current Cloud fixes). Only the SDK interval fast path
changes between separate-process comparisons. Full measurements are in
[ohl_interval_cpu_20261022.json](ohl_interval_cpu_20261022.json).

- Full 2025 ordinary native loop: 106 default virtual windows, original 460-day
  source requests, 9,360 synthetic rows, 4,000 score rows, 585 cash sessions.
  No tracemalloc/cProfile. Wall **283.46 -> 197.44 s** (30.3% less); process CPU
  **283.35 -> 197.39 s**. RSS high-water **197.02 -> 194.83 MiB**.
- All 30,145,595 serialized output bytes are equal: preparation contexts, every
  signal, source-read windows, trades, cash/equity, Risk and machine checkpoints.
  Both give 102 trades, 596 non-null signals, 315 initial history days and all
  252 valid history slots. SHA256:
  `38f2052de36387b55962ac29bc17de8554226c9b54ece5b97fe4080e5f00f957`.
- Layer timers: formula execution **115.25 -> 29.76 s**; static-prefix execution
  **161.86 -> 75.44 s**; preparation **204.38 -> 117.32 s**. These timers nest,
  so do not add them. Per-bar workflow remains about 10.5 s. There are still
  954 compiler calls costing about 89.5 s. Synthetic row retrieval is 0.14 s;
  this does not measure remote market-data transport, storage or paging.
- Dense history scaling: 131,072 one-minute warmup rows, four ten-score-bar
  native chunks, unchanged graph and source policy. No tracing. Total wall
  **169.98 -> 98.80 s**, CPU **169.82 -> 98.75 s**, RSS **273.32 -> 272.87 MiB**.
  Continuation replay portions **34.65/33.00/32.68 -> 15.52/16.36/15.09 s**.
  All four context/ledger hashes match; each prefix batch remains <=4,096 rows.
  This short dense fixture does not establish 252-session admission; the full
  annual fixture above does.
- Separate tracemalloc check: 8,192 history rows and four ten-bar chunks.
  Python allocation peaks remain **44.0/29.5/29.6/29.6 MiB** in both versions;
  final traced retention is 5.125 MiB in both. All four hashes match. Do not use
  these traced durations as throughput evidence.
- SDK clock-pack microbenchmark, 4,096 rows, three repeats: median
  **0.720 -> 0.160 s**, identical feature-row hash. This includes the whole clock
  pack executor, not only raw interval comparisons, and is not end-to-end.

## Safety and regression checks

- 333 formula tests pass, including 48 interval regressions (boundaries, duplicate
  and empty/reversed unions, random overlaps, compiled aliases, exact booleans,
  missing rows, non-string/custom values, immutable AST, quality bypass/evidence).
- 82 computation replay/checkpoint/bounded-warmup tests pass.
- Trading direct consumer: 7 tests pass.
- Cloud runner/empty-tail: 191 pass; three pre-existing failures reproduce
  identically against the unchanged baseline SDK:
  `test_load_persisted_running_backtest_reconciles_worker_ownership[False-failed-True]`,
  `test_worker_pool_dispatch_waits_for_database_terminal_state_once`, and
  `test_stateful_precompute_keeps_rolling_window_ahead_of_state_machine`.
- 75 focused Cloud stateful warmup/prefix/source/signal tests pass. No
  production Cloud code is changed here.

## Reproduce without live data

Use the saved, unchanged canonical workflow export and installed SDK/Cloud
consumer dependencies. Both benchmarks operate only on deterministic fixtures.

```bash
PYTHONPATH=src python benchmarks/benchmark_string_intervals.py canonical.json
# Fresh process for each SDK checkout, same Cloud checkout and same canonical:
PYTHONPATH=/baseline-sdk/src:/cloud/backend/src python benchmarks/benchmark_ohl_native_cpu.py canonical.json --label baseline --output baseline.json --artifacts baseline-output
PYTHONPATH=/candidate-sdk/src:/cloud/backend/src python benchmarks/benchmark_ohl_native_cpu.py canonical.json --label candidate --output candidate.json --artifacts candidate-output
cmp baseline-output/baseline-output.json candidate-output/candidate-output.json
# Separate diagnostic, not used for wall-time comparison:
PYTHONPATH=src:/cloud/backend/src python benchmarks/benchmark_ohl_native_cpu.py canonical.json --label profile --output profile.json --chunk-limit 3 --profile
```

The native benchmark replaces only external retrieval/persistence. It exercises
ordinary `_replay_virtual_chunks`, `_load_market_data`, preparation and Risk/EE;
it is not the `researchDataWindow` contract path. Captured outputs add identical
benchmark-only snapshot overhead. Async layer thread-CPU excludes offloaded
preparation; whole-process CPU includes it. The memory fixture is also available
in Cloud `scripts/benchmarks/benchmark_stateful_virtual_chunk_memory.py`; its
tracemalloc is for allocation diagnostics, never production throughput claims.

## Remaining work and deployment boundary

The original 460-day source loads and static recomputation remain, as do compiler
validation calls. A generic cross-chunk kernel checkpoint cannot simply be
reused across moving source origins: EMA/ATR, bar indices and lag boundaries
could change. A bounded, mutation-isolated compile cache is a separate possible
optimization, not part of this low-risk patch. No history, calendar, score rules,
quantity, fees, Risk, EE or 2025 window were reduced to obtain these timings.

Activation requires this SDK commit in the research Python runtime. The Cloud
service image copies named build context `ati_shared_sdk` into
`/app/packages/ati-shared-sdk`; Compose can mount the SDK read-only there. Docker
research workers instead use the image selected by `STRATEGY_STUDIO_WORKER_IMAGE`
and do not inherit that service bind mount. Rebuild the configured research
worker image from the updated SDK context and recreate the Strategy Studio
service only when an update is authorized and the retained active run is safe.
Updating the SDK checkout or restarting the API alone does not prove the worker
contains the patch. Verify its actual SDK source digest. No frontend, trading
service, base dependency image, resource limit or security setting needs change.
This commit is source delivery, not deployment or evidence that an already
running worker has changed.
