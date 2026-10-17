# Shared historical replay

`ati_shared_sdk.common.historical_runtime` owns the canonical historical bar loop,
position state, Risk/EE/fill economics, price grids, fees, full-vector workflow
projection, and causal EE warmup. Cloud uses thin context adapters around these
same implementations. No broker, Orders writer, repository or deployment client is
created by the isolated prepared consumer.

## Prepared Report consumer

The public module is `historical_runtime.prepared`:

- `capability(workflow, execution)` returns availability, reason, engineVersion and
  a digest of installed shared SDK source, Python/model/numerical dependency versions,
  and the actual America/New_York timezone bytes. The digest is cached per immutable
  worker process; dependency or timezone upgrades require restarting the worker.
- `history_requirements(workflow)` returns the canonical per-source typed history
  requirement, including EE ATR context. Use `HistoryCoveragePlanner` before CPU
  replay, including its historical `first_evaluation` check.
- `prepared_manifest(**payload)` seals the normalized workflow, frozen execution,
  exact instrument, raw-normalized bars, session and activation boundary.
- `run_prepared(**payload, expected_manifest=..., cancellation=threading.Event())`
  runs synchronously in a dedicated worker thread. It creates its own asyncio loop
  and receives data only. Acquisition, durable job fencing and atomic publication
  remain the caller's responsibility.

Payload fields: workflow, execution, instrument, bars, warmup_bars, session,
selected_at. Bars have aware interval-start timestamp, symbol, timeframe, OHLCV,
and is_closed=True. Optional start/end must exactly match the interval. Available
and revision clocks cannot be later than bar completion. Unknown bar fields fail
closed. The outer provider retains the original source content hash and explicit
normalization/closure evidence. No provider dataset version is invented.

The caller must obtain and validate a versioned authoritative NY cash-session
calendar before preparation. The CPU boundary checks exact 09:30 to 16:00 or 13:00
same-day session shape and calendar hash; it cannot authenticate an external
calendar source. The outer provider also verifies complete causal warmup slots.
Unscored warmup is supplied intact to source-node inputs and the original EE ATR
history helper. It never enters the economic bar loop. The source-session and
adjustment policy must be explicit in the outer data manifest.

The first supported capability is deterministic single-asset, single-timeframe
US USD equities/ETFs with confirmed point value 1 and a broker-evidenced tick grid
matching the shared price resolver. Supported bar intervals align with 20-minute
selection checkpoints and both standard/early cash closes. Only the explicitly
listed bar source, indicator/computation, signal-rule and trade-signal-batch nodes
are admitted. Runtime-dependent Risk rules, unsupported type/scope/action bindings,
stateful/multi-asset/multi-timeframe workflows, custom execution fields, pyramiding
and task holding overrides return explicit unsupported reasons. There is no
per-bar approximation, fabricated signal, zero-cost fallback or live-order route.

Execution uses a positive finite initialCash/defaultQuantity, next_bar_open,
flattenAtEnd=True, resolved IBKR fee profile and supported fixed-tick slippage.
Outputs include original closed-lot trade facts, net realized PnL, equity/account
risk evidence and complete provenance. `closedLotCount` is not trade-round count.
Each actual opening receives a monotonic positionGroupId; partial closes retain
it, and exactly one finalClose completes the quantity ledger. `roundCount` counts
only completely closed groups, including distinct same-bar reopenings.

Results are publishable only after the caller verifies the frozen input/engine
manifest and current fenced job identity. Cancellation and partial failures must
never publish a partial day. Capability must remain unavailable in an integration
until its full end-to-end parity and transaction tests pass.
