# Recorded BBE75 local validation

The test uses the existing BBE75 C0 snapshot at
`cloud/tests/strategy_studio_service/fixtures/bbe75_market_only_workflow.json`
and the existing independent IBKR MNQM5 1m, 5m and 15m Parquet shards for March
and April 2025. Each stream keeps its original OHLCV, missing clocks and row
order. The only additional input columns are timestamp projections used by the
local transport and the frozen New York close clock.

The Rust executable recognizes the exact frozen workflow SHA and runs its
typed EMA200, MACD, RSI, crossings, pivot confirmation, close-time alignment
and one-time event consumption. A restricted native ledger produces the
orders, protective exits, fees, position marks and settlement evidence. It is
bound to the pinned single-position, one-contract, next-observed-open BBE75
case. Rust emits `report-facts.json` with entry and settlement receipts, sampled
equity curves, observed data days, and the sparse account journal alongside a
digest over every account observation. The single-process `bbe75-studio`
command constructs both Studio reports in Rust, including the simulation
account journal, causal evidence, and acceptance checks. The hybrid runner
remains available as the comparison baseline and binds the same event facts
to the existing Python Studio report builders.

The Rust report supports the frozen BBE75 workflow, MNQM5 replay request,
standard Backtest and deployment-readiness Simulation templates, and the
long and smoke windows below. The two embedded request-default projections
come from frozen Studio request models before execution. The workflow identity
and date range are bound at runtime. All execution values, digests, and metrics
are produced from the recorded input during the current run.

The comparator checks the independent Rust ledger against the frozen Python
economic events. It also checks the full Studio event stream, trade details,
report business fields, and the business events and coverage inside the bounded
report trace. This includes the complete account-observation digest and the
retained audit journal in Simulation. It keeps the original generated time and
computation telemetry in the reports and identifies those differences in the
comparison.

## Reproduce

Use the ordinary Python package and Cargo setup from the parent README.
Archive SDK commit `a4c8e8f6f3db8933fd8c6bb349d204045998aed7` and Cloud commit
`d3b2c3ed4de0eac0bf6b236d88c0741510d1a508`. The Python runtime reads only
the archived SDK `src`, Cloud `backend/src`, the Studio startup file, and
the workflow-v3 contract documents, as in the parent validation. Use the
same pinned arm64 runtime image for both sides. Build the current Rust crate
with `cargo build --locked --release`.

1. Run `freeze.py MNQ_SOURCE WORKFLOW_JSON FIXTURE` using Python 3.11 and
   PyArrow 22.0.0. `MNQ_SOURCE` is the local directory with the separate
   `bar_1m`, `bar_5m`, and `bar_15m` subdirectories. The performance fixture
   begins scoring on March 10. The preliminary two-day case is `--smoke`.
2. Inside the local runtime container, run `studio.py FIXTURE PYTHON_OUTPUT MODE`
   once for `backtest` and once for `simulation`. Repeat for the Rust candidate
   with `--rust-bin /path/to/ati-replay-prototype` and fresh output directories.
   Bind-mount the input read-only and use an isolated network.
3. Run `compare.py PYTHON_OUTPUT RUST_OUTPUT` separately for each task. Use
   `check_indicators.py FIXTURE RUST_OUTPUT/rust-features/features.jsonl` in
   the pinned Python runtime to verify the indicator values directly against
   the SDK reference operators. Report differences return a nonzero status.
4. Use `benchmark.py FIXTURE OUTPUT RUST_BIN --repeats 3` for an initialized
   process and add `--cold` for fresh CLI processes inside the same container.
   The pinned runtime image sets `PYTHONDONTWRITEBYTECODE=1`. Keep the same
   bytecode policy and package installation for both lanes in each comparison.
   To measure a preinstalled runtime, copy both frozen source archives to the
   container filesystem and use their paths in `PYTHONPATH`. Set
   `PYTHONDONTWRITEBYTECODE=` and `PYTHONPYCACHEPREFIX=/tmp/ati-pycache` so that
   the benchmark driver can cache its imports before either timed CLI starts.
   Each cold task still launches a new process and imports its own dependencies.
   Give both lanes the same one-CPU, 2-GiB container. Every timed task reads
   and checks the input again, executes and writes the complete Studio report
   and trade details, and reads both files back. The event-parity run emits
   extra diagnostic verification streams. Both benchmark lanes turn off
   those streams in the Python report adapter. Rust still emits its native
   facts. The candidate records native execution, receipt decoding, Studio fact
   projection, and Studio report construction times in `measurement.json`.

Real OHLCV and report artifacts are local. The checked-in harness contains
only the workflow hash, input contract and executable validation code.

## Single-process report comparison

Run the release binary in the same local container and mount `FIXTURE` read-only.

```sh
ati-replay-prototype bbe75-studio FIXTURE NATIVE_BACKTEST backtest long
ati-replay-prototype bbe75-studio FIXTURE NATIVE_SIMULATION simulation long
python compare.py PYTHON_BACKTEST NATIVE_BACKTEST
python compare.py PYTHON_SIMULATION NATIVE_SIMULATION
python check_native_contracts.py CONTRACTS NATIVE_BACKTEST NATIVE_SIMULATION
```

`CONTRACTS` is `rust/replay/src/recorded/studio/contracts`. Repeat the two
native commands with `smoke` to cover terminal flattening. The full-output
commands write raw signals, the native economic stream, and the projected
Studio event stream. Add `--report-only` to the final CLI position to skip
the additional Studio audit stream used by the differential verification.
Native execution and report inputs stay inside the same process in both modes.

For the speed comparison, freeze the hybrid CLI and the accompanying release
binary at SDK commit `c18f643ada07e0d24d869a9886a34de98210369c`. Keep the same
Python SDK and Cloud snapshots listed above. Run in a single local, isolated,
one-CPU, 2-GiB container:

```sh
python benchmark_native.py FIXTURE OUTPUT FROZEN_HYBRID_STUDIO_PY HYBRID_BIN NATIVE_BIN --repeats 5
```

This launches a new CLI process for every timed task, alternates order, and
times through report and trade file readback. It checks all business fields
and the complete report trace of each hybrid/native pair. The reports retain
their measured engineering fields and generation time.

Use `python benchmark.py FIXTURE OUTPUT RUST_BIN --native --repeats 3`
to compare the frozen Python runtime directly with the single-process Rust
report command. Both lanes start a new process and include report readback.

## Single-clock opening-range workflow

Use the cloud fixture `tests/strategy_studio_service/fixtures/mnq_opening_range_state_machine.json`.
This workflow reads the independent `5m.arrow` stream. The state machine
uses the bar's New York label time. The local lifecycle uses one MNQ contract,
IBKR fees, one tick of slippage and next-observed-open market orders. Both
task modes use the manifest's scoring start.

Run these commands from the Rust crate with the Studio Python runtime on
`PYTHONPATH`. Set `MODE` to `backtest` or `simulation`. Use a fresh reference
directory and trace file for each mode.

```sh
python validation/recorded/freeze_single_clock_task.py "$FIXTURE" "$WORKFLOW" "$REFERENCE" "$MODE"
if [ "$MODE" = simulation ]; then
    "$RUST_BIN" historical-studio-signal-trace "$FIXTURE" "$WORKFLOW" "$TRACE" "$MODE" "$(cat "$REFERENCE/source-start.txt")"
else
    "$RUST_BIN" historical-studio-signal-trace "$FIXTURE" "$WORKFLOW" "$TRACE" "$MODE" "$(jq -r .runId "$REFERENCE/request.json")"
fi
python validation/recorded/check_single_clock_signals.py "$FIXTURE" "$WORKFLOW" "$TRACE" --mode "$MODE" --python-task "$REFERENCE"
```

The reference includes the complete Python Studio report and the observed
worker events. The comparator checks each computed feature row, transition
and signal against the Python graph. It checks the scored signals, lifecycle
event order, identities and economic fields against each task. It compares
all trade rows and data-day equity with the corresponding report. It also
checks the full simulation account observation digest and retained
observations. Building the remaining opening-range report sections and
connecting the workflow to the worker entry point are separate work.
