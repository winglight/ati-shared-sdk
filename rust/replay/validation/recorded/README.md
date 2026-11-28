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
case. The local Studio adapter uses the compiled graph and native holding
decisions. It still uses Python for Studio settlement replay and the complete
report, including charts, diagnostics, trading history and simulation account
evidence. The comparator checks the independent Rust ledger against the Python
economic events. It also checks the full Studio event stream, trade details,
report business fields, and the business events and coverage inside the bounded
report trace. It keeps the original generated time and computation telemetry in
the reports and identifies those differences in the comparison.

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
   Give both lanes the same one-CPU, 2-GiB container. Every timed task reads
   and checks the input again, executes and writes the complete Studio report
   and trade details, and reads both files back. The event-parity run emits
   extra diagnostic verification streams. Both benchmark lanes turn off
   those streams in the Python report adapter. Rust still emits its native
   facts.

Real OHLCV and report artifacts are local. The checked-in harness contains
only the workflow hash, input contract and executable validation code.
