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
uses the bar's New York label time. The default fixture uses one MNQ contract,
IBKR fees, one tick of slippage and next-observed-open market orders. Both
task modes use the manifest's scoring start. The lifecycle evaluates entry
candidates in workflow order. A pending entry blocks later candidates on
the same bar. Signals observed during a held position can drive a reverse
exit without creating a new entry on that bar. Simulation records submitted
entries without a following bar as `END_OF_WINDOW`.

The single-clock graph accepts an indicator pack feeding the decision node
directly or through a chain of state-machine nodes. The verified indicator
pack kernels include ATR, EMA, RSI, SMA and the three MACD outputs.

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
observations.

The local `single-clock-studio` command runs the graph, lifecycle and report
builder in one Rust process. Prepare a normalized Studio request, inclusive
report window, and the acquisition or chart sampling plan before starting
the replay. Use the same plans with the Python reference and the native run.
The report comparison includes trade and market charts, daily equity,
simulation audit and rule evidence, and every retained business event.
It checks the native trace digest independently. Generation timestamps,
worker logs, and per-engine computation measurements describe the runtime
that generated each report.

```sh
python validation/recorded/freeze_single_clock_task.py "$FIXTURE" "$WORKFLOW" "$REFERENCE" "$MODE" --studio-plan
"$RUST_BIN" single-clock-studio "$FIXTURE" "$WORKFLOW" "$REFERENCE/studio-plan.json" "$RESULT"
python validation/recorded/check_single_clock_report.py "$REFERENCE/report.json" "$RESULT"
```

Run both modes and pass their reference directories to
`benchmark_single_clock.py`. It stages the same independent 5m bars in the
Python local worker's fixture database before timing. The Rust process
reads the recorded Arrow stream, and the Python process reads that prepared
fixture database. Every timed sample launches a new process and reads back
both the report and trade list. The plans cover the default task template
and deployment-readiness baseline execution.

The prepared worker also accepts this baseline through `historical-studio`.
For a single-clock workflow the binary asks for the declared 1m, 5m or
15m series. The SDK streams that independent series from Redis using the
prepared source's frozen warmup bounds. For the opening-range variants,
adjust the range's completeness test and rolling window to match the
number of labels in the chosen interval. To compare reports persisted by
the Studio workers, add the Cloud `scripts` directory to `PYTHONPATH` and use
a disposable local Redis Unix socket and a fresh output directory.

```sh
python validation/recorded/check_single_clock_worker.py "$FIXTURE" "$WORKFLOW" "$RUST_BIN" "$REDIS_SOCKET" "$RESULT"
```

This check includes the worker's Redis reads and report readback with an
already running worker host. Add `--cold-repeats 3` to launch a fresh worker
process for each timed task. Redis preparation happens once before timing.
The cold samples include Python imports, worker validation, any Rust child
startup, Redis reads, report generation, and JSON report readback. Both lanes
use the same frozen request and write the report to the same type of local
filesystem. The verifier compares each pair and records separate medians
for backtest and simulation in `benchmark.json`.
`benchmark_single_clock.py` instead times the standalone Rust command from
Arrow and the standalone Python task from its fixture database. Both worker
modes require the complete business event population to fit within the
report's trace retention limit for the chosen fixture.
Use `--scored-bars` to select a shorter admissible window for a dense trace.
The local worker check writes the full report once and reads it once in each
lane. Reuse the same container resources and install timed binaries into its
filesystem before collecting samples.

The prepared transport keeps bare UTC OHLCV Arrow payloads columnar through
window clipping and bounded wire encoding. Payloads carrying additional
fields follow the existing row reader. Both routes use the same checksummed
Redis references and the same Rust wire protocol. Use `--row-transport` with
the worker check to compare the two routes on the same input.

The opening-range comparison also accepts `--initial-cash`, `--quantity` for
whole futures contracts, `--slippage-ticks` for nonnegative fixed ticks,
`--fee-profile` for IBKR v1 or v2, `--commission-per-contract` and
`--commission-multiplier` for the historical simulation fee multiplier.
`--commission-model` exercises model-only IBKR, fixed-rate or no-fee tasks.
Use `--max-holding-bars` for the task-level exit rule and
`--simulation-workflow-exits` to select it through Simulation's explicit
workflow exit configuration. The workflow can also use a fixed-point or
percentage stop and a holding limit defined in bars or seconds. Use
`--fill-model bar_close` to compare market fills at the observed close,
`--max-notional` to exercise rejected entries, and `--acceptance` to compare
historical simulation thresholds.
Narrowed trading windows exercise time-window rejections. Repeated daily
entries with `maxTradesPerDay` set to one verify that the next candidate is
blocked using the confirmed fill count. The simulation report connects the
risk check to the journal prefix used to count those fills.

Use `--backtest-monte-carlo` to compare the existing Studio post-run
Monte Carlo analysis using each lane's persisted run summary, curves and
trades. The verifier runs the same analysis on both outputs with 200
iterations. Historical simulation's inline stress analysis remains outside
this Rust path.

## Prepared shared account

`prepared-portfolio` reads independently fingerprinted Arrow files and
prepared signal occurrences from a local manifest. `run_prepared_portfolio`
requests the same streams by symbol and timeframe through the SDK subprocess
transport. Each instrument carries its own tick size, point value and
per-contract fee. The ledger uses one balance, one position capacity and
one daily confirmed-entry count across the instruments.
Frozen execution limits can constrain shared gross leverage, exposure per
instrument and short entries. The fill check uses each held instrument's
latest observed mark and its own point value.

The event clock processes completed bars before opens at the same timestamp.
Opening gap checks use the opening quote. Source order in the manifest
breaks ties between signals on simultaneous bars. A pending entry reserves
capacity and fills at the next observed open of its instrument. The UTC
entry limit is checked again on the fill day. Each held instrument settles
on its own standing protection, next observed open, or last observed close.
The report contains the full event sequence, trades, balance, equity and
confirmed daily entry counts.

```sh
python validation/recorded/check_prepared_portfolio.py "$RUST_BIN" "$RESULT" --redis-socket "$REDIS_SOCKET"
```

The verifier uses deterministic MNQ, MES and M2K fixtures on independent
5m and 1m clocks. Its Python reference uses the SDK price, fee, exposure
and daily-entry rules. It checks the shared-account report through Arrow and Redis, including
overlapping holdings, ambiguity between stop and target, shared capacity,
day rollover on a pending order, a decimal tick and a corrupted source checksum.

An instrument can supply a frozen single-clock workflow and quantity in
place of prepared signal occurrences. The native process evaluates the
indicator and state-machine warmup, scores only the task window, and
binds the generated signal to the close of its own source bar. The plan
also accepts entry rules for fixed notional and canonical New York trading
windows. The Python reference calls the SDK evaluators for both rules.

Frozen account rules can lock entries for a Chicago trading session or halt
them at a trailing equity floor. The session rolls at 17:00 Chicago time.
Account checks use each observed instrument's adverse range and causal marks
for other holdings. A standing stop caps that instrument's adverse exposure.
An intrabar account liquidation resolves through the triggering instrument's
executable stop tick. Remaining holdings settle on their own observed prints,
and pending entries are canceled immediately. The report retains the rule
identity, account transitions and the rule associated with each forced exit.

The Studio adapter selects this path with `execution.sharedAccountReplay`.
Each requested instrument evaluates its own projection of the same
workflow. The current integration supports the next-observed-open market
execution and Strategy signal exit scenario. Studio projects the shared
ledger into its existing report and inline Simulation analysis builders.
Run `cloud/scripts/check_local_shared_account_studio.py` with the recorded
fixture, opening-range Workflow JSON, release binary, disposable Redis
socket and a fresh output directory. Use `--max-positions 1` for a shared
capacity block, `--account-loss session` or `--account-loss floor` for a
frozen account-policy comparison, `--inline-stress` for stress-report parity, or
`--cold-repeats 3` to start fresh processes and read each report back.
