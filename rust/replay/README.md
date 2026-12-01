# ATI historical replay prototype

This standalone Rust crate compares native historical replay with the Python
Strategy Studio Backtest and historical Simulation runners. The synthetic MNQ
lane below exercises one deterministic 5-minute workflow. The recorded BBE75
lane uses three independent IBKR MNQM5 streams and compares full Studio reports
alongside the native ledger. See the [recorded BBE75 validation](validation/recorded/README.md)
for its data, supported workflow and reproduction steps.

## Synthetic workflow

The compiler accepts a single source, an indicator pack computing close minus
open, one long-only threshold rule, and the trade signal batch output. The plan
applies a fixed-points protective stop and a maximum holding-bars rule. Execution
supports a single position, integer MNQ quantity, market orders at next open or
at bar close, on-grid prices and slippage, explicit fixed per-contract fees,
and the Simulation fee multiplier. The supported pre-entry Risk policy is the
explicit empty rule set. The CLI rejects unsupported contracts at compilation
and checks the input checksum, Arrow schema, bar clock, OHLC values and exact row
count. Both engines surface the existing terminal error when a bar-close entry
cannot be flattened at a strictly later time.

The comparison records the native formula value and per-bar account state,
signals, admission, orders, fills and exit decisions. The trade report carries
entry/exit prices and times, quantities, reasons, fees, gross and net PnL, ending
cash and maximum drawdown. The baseline calls the pinned Python Studio runners,
including the ordinary Simulation adapter and its native causal validation.
The two local outputs use a common evidence projection. The fixture reader and
report directory are local test harnesses; the scope includes neither the
production data service and database nor the full Studio report schema or
specialized simulation branches.

## Reproduce

The pins and workload identities are in [validation/baseline.json](validation/baseline.json).
The example assumes adjacent SDK and Cloud repositories and the pinned Linux
arm64 runtime image in the local Docker daemon. The working SDK Python package
uses its normal packaging. The Rust binary is built separately with Cargo.

From the workspace containing both repositories:

```sh
replay_workspace="$PWD"
replay_src="$replay_workspace/ati-shared-sdk/rust/replay"
replay_lab="$(mktemp -d)"
mkdir "$replay_lab/sdk" "$replay_lab/cloud"

git -C "$replay_workspace/ati-shared-sdk" archive c073a8be4b09b5c06062247b1e9aff273067875d src |
  tar -x -C "$replay_lab/sdk"
git -C "$replay_workspace/cloud" archive 056bd3fac0466254d78cf0d145ef5b464eb659ed \
  backend/src docker/start_strategy_studio_service.sh \
  docs/strategy_studio/research_workflow_v3/contracts |
  tar -x -C "$replay_lab/cloud"

docker run --rm --mount "type=bind,src=$replay_src,dst=/replay" -w /replay \
  rust:1.91-slim-bookworm@sha256:8514999d4786ef12efe89239e86b3d0a021b94b9d35108c8efe6c79ca7dc1a65 \
  cargo build --locked --release

python "$replay_src/validation/fixture.py" "$replay_lab/long" --rows 448611 --batch-size 2048
python "$replay_src/validation/trial.py" "$replay_lab/long" "$replay_lab/measurements" \
  --sdk-snapshot "$replay_lab/sdk" --cloud-snapshot "$replay_lab/cloud" \
  --rust-bin "$replay_src/target/release/ati-replay-prototype"
```

Fixture generation uses Python 3.11+ and PyArrow 22.0.0. For short and no-trade
comparisons generate 145 rows in batches of 17 and 64 rows in batches of 13 with
`--no-signals`, respectively. Pass `--case short --repeats 1` or
`--case zero --repeats 1` when running those trials.

Each trial starts fresh, network-disabled containers in alternating engine
order on the same runtime image with one CPU and 2 GiB. The wall-clock interval
starts with command launch after warming the Arrow file. It includes startup,
workflow preparation, data verification and decoding, execution, event/report
serialization and report readback. Docker setup time is recorded separately.
Five matched pairs per task are used to compute the long-fixture speedup. The
output includes every event and trade projection, timing and memory, the first
divergence if present, and a summary.

## Prepared Studio tasks

`historical-studio OUTPUT` accepts the versioned
`ati-studio-historical-plan.v2` contract. The SDK Python package includes
`ati_shared_sdk.common.rust_historical.run_historical_studio` for subprocess
lifecycle, bar framing, cancellation, and report readback. Its normal Python
package installation supplies the adapter. Build and provision the Rust
executable separately with Cargo. The market reader remains with the service
that prepared the immutable references.

The local Coded Signal build uses a WebAssembly module in the same executor
process. Build the module with Rust 1.97 and the `wasm32-wasip1` target, then
build the executor with its `studio-script` feature.

```sh
cargo +1.97 build --manifest-path script_vm/Cargo.toml --release --locked --target wasm32-wasip1
cargo +1.91 build --release --locked --features studio-script
cp script_vm/target/wasm32-wasip1/release/ati-studio-script-vm.wasm target/release/
```

The executor loads the module only when the prepared workflow contains a
Coded Signal node. Calls use bounded memory and instruction budgets. The
module receives the feature payload and node configuration, plus read access
to the packaged IANA timezone database.

For local cold-start comparisons, place an `ati-studio-script-cache.toml`
beside the executable with a `[cache]` table and a writable `directory`.
Run `ati-replay-prototype historical-studio-prepare-script-cache` on the
installed executable to compile the VM module and verify that it can run a
HOLD script before starting the timed runs. Each task compiles its own
strategy source inside the guest.

The plan contains the task kind, run identity, effective workflow and request,
scoring window and optional report sampling metadata. The executor validates
the plan and emits `READY` before reading bars. The data stream supplies
independent 15m, 5m and 1m series in that order. Each series contains frames
of up to 8192 rows, followed by a zero-length frame. The final frame is
followed by EOF. The plan is UTF-8 JSON with a little-endian 32-bit byte length.
A bar frame starts with a little-endian 32-bit row count. Each row contains
the signed 64-bit UTC label, signed 32-bit New York close second, five
binary64 OHLCV values and one flag byte. Bits 0 and 1 retain the source's
explicit end and closed indication. All numeric values use little-endian
encoding. A successful exit publishes `studio-report.json`, `trades.json`
and `measurement.json` to the caller-owned output directory.

`historical-studio-arrow OUTPUT` accepts the same plan. It returns the ordered
source identities in an `ARROW SOURCES` receipt. The SDK binds those identities to
the existing immutable Redis references, sends the length-prefixed read
descriptors, and then sends the original Arrow payload bytes. Each payload is
length-prefixed and checked by the Rust process against the frozen source before
evaluation. The Studio adapter can also supply a trusted local Redis Unix socket
so the same Rust process fetches and decodes the original Arrow chunks.

Both task kinds currently accept the three-clock MACD/RSI/EMA/pivot workflow
family. The compiler resolves node
roles through graph input ports. It binds indicator periods, supported scalar
entry expressions, reference-stop offsets and reward/risk ratios from the
workflow. Node IDs and array order can change within this compatible graph
family. The other graph semantics still require the supported structure. Execution
supports single-position MNQ baseline requests with the IBKR default fee
profile, next observed open, configured fixed-tick slippage and the validated
reference-price stop, reward/risk take-profit and terminal flatten policies.
Simulation carries the original request identity into the account audit.
Backtest chart sampling follows the ordinary Studio report windows. Raw bars
are held in bounded windows, with 15m EMA and 5m signal context retained as
derived values. Unsupported strategies, source models, task policies and
post-run analysis requests return an error. The frozen `bbe75-studio`
command is still available for offline comparison.


The full Studio replacement requires parity with the existing task surface.
The current executor covers the verified three-clock market-only workflow
family. The remaining compatibility work includes other built-in workflow
nodes and interpreters, windowed formulas, state machines and execution
feedback, legacy user-authored coded signal nodes, asset and data-source
variants, portfolio sizing and concurrent lots, the registered fee, Risk and
Exit Engine policies, and the configured Simulation templates and post-run
analyses. These contracts are exercised by the current Studio and SDK test
suites. Run the same task inputs through both engines locally and compare
ordered economic events and the full Studio business report for each path
before adopting the worker in production.
