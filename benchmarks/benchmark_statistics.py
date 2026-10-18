"""No-profile, alternating baseline/candidate statistics and frozen-graph checks.

Run from the SDK root with PYTHONPATH=src and an untouched reference source:
python benchmarks/benchmark_statistics.py --baseline-source /path/to/rolling_statistics.py \
    --output /path/to/stats-benchmark.json

This benchmark is local-only and never enables incremental replay/checkpoints.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import gc
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import platform
import statistics
import time

import numpy as np

from shock_fixture import bars, workflow_payload
from ati_shared_sdk.common.strategy_semantics import rolling_statistics
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def checksum(value):
    """Canonical JSON preserves exact finite float representations, including -0.0."""
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), allow_nan=False)
    for token in encoder.iterencode(value):
        digest.update(token.encode())
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-source", required=True, type=Path)
    parser.add_argument("--sizes", nargs="+", type=int, default=[25000, 100000])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location("statistics_baseline", args.baseline_source)
    baseline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(baseline)
    prefix = "ati_shared_sdk.common.strategy_semantics.indicator_kernels."
    std_kernel = importlib.import_module(prefix + "rolling_stddev")
    quantile_kernel = importlib.import_module(prefix + "session_time_quantile")
    originals = [(module, name, getattr(module, name)) for module, name in (
        (rolling_statistics, "rolling_stddev"),
        (rolling_statistics, "session_time_quantile"),
        (std_kernel, "rolling_stddev"),
        (quantile_kernel, "session_time_quantile"),
    )]

    @contextmanager
    def mode(name):
        for module, attr, original in originals:
            setattr(module, attr, getattr(baseline, attr) if name == "baseline" else original)
        try:
            yield
        finally:
            for module, attr, original in originals:
                setattr(module, attr, original)

    payload = workflow_payload()
    config = next(node["config"] for node in payload["nodes"] if node["nodeId"] == "features")
    plan = ComputationCompiler().compile(config)
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
    variables = {"symbol": "SPY", "timeframe": "1m", "runtimeMode": "backtest"}
    std_parameters = {"window": {"type": "rolling_bars", "bars": 60}, "minimumPeriods": 60, "includeCurrent": True}
    quantile_parameters = {
        "window": {"type": "session_time", "sessions": 60, "sessionTimezone": "America/New_York", "bucketMinutes": 1},
        "minimumPeriods": 60, "includeCurrent": False, "quantile": 0.975, "interpolation": "linear",
    }
    report = {
        "synthetic": True, "profiling": False, "checkpoint_enabled": False,
        "gc_collect_before_timing": True,
        "python": platform.python_version(), "numpy": np.__version__,
        "baseline_source_sha256": hashlib.sha256(args.baseline_source.read_bytes()).hexdigest(),
        "candidate_source_sha256": hashlib.sha256(Path(rolling_statistics.__file__).read_bytes()).hexdigest(),
        "workflow_sha256": checksum(payload), "sizes": [],
    }
    for count in args.sizes:
        rows = bars(count)
        with mode("baseline"):
            features = ComputationExecutor().execute(plan, rows, variables=variables, node_config=config).feature_rows
        std_inputs = {"source": [row["returnOne"] for row in features]}
        quantile_inputs = {"source": [row["absoluteShock"] for row in features],
                           "timestamp": [row["timestamp"] for row in features]}
        context = KernelExecutionContext(rows=rows, variables=variables, node_config=config)
        entry = {"bars": count, "input_sha256": checksum(rows)}
        del features
        for stage in ("rolling_stddev_kernel", "session_time_quantile_kernel", "features", "workflow"):
            measurements = {"baseline": [], "candidate": []}
            digests = []
            for repeat in range(args.repeats):
                # Reverse the first/second order on alternating trials.
                modes = ("baseline", "candidate") if repeat % 2 == 0 else ("candidate", "baseline")
                for name in modes:
                    with mode(name):
                        # Do not carry a prior full workflow's node-result graph
                        # or cyclic garbage into the next timed execution.
                        gc.collect()
                        start = time.perf_counter()
                        if stage == "rolling_stddev_kernel":
                            data = std_kernel.KERNEL.compute(context, std_inputs, std_parameters)
                        elif stage == "session_time_quantile_kernel":
                            data = quantile_kernel.KERNEL.compute(context, quantile_inputs, quantile_parameters)
                        elif stage == "features":
                            data = ComputationExecutor().execute(plan, rows, variables=variables, node_config=config).feature_rows
                        else:
                            result = asyncio.run(StrategyStudioWorkflowEngine().run(
                                workflow, inputs={"bars": rows, "symbol": "SPY", "timeframe": "1m"},
                                variables=variables, trusted_internal_replay=True, compact_internal_replay=True))
                            assert result.status == "completed", result.error
                            data = result.output
                        elapsed = time.perf_counter() - start
                    measurements[name].append(elapsed)
                    digest = checksum(data)
                    digests.append(digest)
                    if stage == "workflow":
                        entry["signals"] = len(data["data"]["signals"])
                        assert entry["signals"] > 0, "frozen graph must exercise nonempty signal output"
                    print(count, stage, name, repeat, f"{elapsed:.9f}", digest, flush=True)
                    del data
                    if stage == "workflow":
                        del result
            assert len(set(digests)) == 1, f"full-output mismatch at {count} {stage}"
            entry[stage] = {
                name: {"seconds": elapsed, "median_seconds": statistics.median(elapsed)}
                for name, elapsed in measurements.items()
            }
            entry[stage]["output_sha256"] = digests[0]
            entry[stage]["equivalent"] = True
            old = entry[stage]["baseline"]["median_seconds"]
            new = entry[stage]["candidate"]["median_seconds"]
            entry[stage]["speedup"] = old / new
            entry[stage]["reduction_pct"] = 100 * (old - new) / old
        report["sizes"].append(entry)
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
