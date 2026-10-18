# Shared Report runtime and adapter contract

Report `historical_runtime.prepared` is an isolated adapter over the same
HistoricalWorkflowSignalsMixin, WorkflowEngine, historical replay/economics,
Risk evaluator and EE compiler used by Studio historical execution. It does not
implement a second state machine. Trading uses the same WorkflowEngine and
Risk/EE semantics with realtime input and broker execution adapters.

The shared node/context registry describes verified input contracts. Prepared
supplies causal single-asset bars, flat-entry positions, quantities, session
calendar, order/realized-loss history and observed stop context. Unknown nodes,
unclassified contexts, multi-asset/timeframe inputs, position-dependent graphs
and unsupported execution policies remain rejected. Admission is not proof that
an arbitrary external context exists. Add context contracts with tests alongside
shared semantics, not another service-owned node or risk whitelist.

`pretrade_risk.bind_pretrade_risk_rule` is the common binding previously present
only in live Risk: an enabled configured EE ATR hard stop supplies the Risk ATR
multiple unless explicitly overridden. Historical replay supplies the completed
signal bar's causal ATR. Missing stop/ATR remains blocked; no distance is guessed.
The live strategy producer's distance resolution also delegates to this module.
Non-finite estimated risk must fail closed in the shared evaluator.

## State provenance

A report combination freezes a source anchor from its selected history start
(or creation date in New York). Source acquisition uses that anchor rather than
the current report day. The canonical initial state is the first supplied source
row, as in ordinary backtest; this is not a restoration of unobserved live history.
All supplied preceding bars establish feature/state-machine state but are not
scored. The manifest records source start, raw/normalized hashes and SDK digest.
Missing required historical RTH rows fails closed for state-machine workflows.

The v6 Second Pullback graph has no daily state reset. Daily scoring therefore
must retain its fixed historical source prefix. A finite indicator warmup is not
proof that state-machine or recursive indicator memory can be discarded.

## Remaining boundaries

The current Report adapter replays the fixed source prefix. Exact bounded
incremental acquisition/checkpoint persistence is a separate optimization; do
not claim this adapter is incrementally bounded. Cloud's FeatureCheckpointReplay
already carries native state-machine checkpoints, but its bounded computation
path does not yet support this graph's session VWAP. It retains full source
history for exactness. Reuse/extract that adapter and extend the same SDK kernel
when adding incrementality; never fork the algorithms.

Simulation retains its own stateful scheduling and real trading retains broker
fill handling. Compare feature/state/intent/Risk/EE traces for equal inputs;
real and simulated fill PnL need not match. Docker named contexts and source
imports do not attest the deployed SDK digest. Deployment verification is
separate from source-level regression; this change does not deploy.

Cross-chunk next-bar-open fills carry the previous completed bar's EE ATR in
ReplaySession. A first-row fill must use that prior observation exactly as an
unchunked replay does, not drop it at a page boundary or use a future fill-bar ATR.
The cross-day regression compares complete EE price evidence and economics,
not only trade counts.
