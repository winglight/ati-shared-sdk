#!/usr/bin/env python3
"""Reproducible, single-thread regime runtime measurements; never an SLA claim.

Run from the SDK root:
  PYTHONPATH=../deps:src python3 tools/benchmark_regime_indicators.py \
      --output docs/regime_benchmark_20261010.json

Each case/mode runs in a fresh subprocess. Timings use perf_counter_ns with
tracemalloc disabled. RSS is process-wide high-water RSS, not allocation-only
indicator memory. Inputs are generated outside push timers; output history is
not retained. Enabled and empty ComputationExecutor cases retain input/output batches, as the
public batch API requires; compare these like-for-like, not against streaming push.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import gc
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import random
import resource
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
SEED = 20261010
THREAD_ENV = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")
SOURCE_FILES = (
    "src/ati_shared_sdk/common/strategy_semantics/regime_indicators.py",
    "src/ati_shared_sdk/common/strategy_semantics/regime_runtime.py",
    "src/ati_shared_sdk/common/strategy_semantics/regime_research.py",
    "src/ati_shared_sdk/common/strategy_semantics/regime_market_data.py",
    "src/ati_shared_sdk/common/strategy_semantics/regime_source_binding.py",
    "src/ati_shared_sdk/common/strategy_semantics/indicator_kernels/regime.py",
    "src/ati_shared_sdk/common/strategy_semantics/indicator_kernels/base.py",
    "src/ati_shared_sdk/common/strategy_semantics/indicator_kernels/registry.py",
    "src/ati_shared_sdk/common/strategy_semantics/indicator_kernels/builtins.py",
    "src/ati_shared_sdk/common/workflow_runtime/computation_contracts.py",
    "src/ati_shared_sdk/common/workflow_runtime/computation_migrations.py",
    "src/ati_shared_sdk/common/workflow_runtime/computation_executor.py",
    "src/ati_shared_sdk/common/workflow_runtime/computation_compiler.py",
    "src/ati_shared_sdk/common/workflow_runtime/formula_feature_engine.py",
)
UPPER_SCALES = [4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 384, 768, 1536, 2499]
DATA_CONFIG = {
    "symbol": "BENCH", "contract": "SYNTHETIC", "priceField": "close", "timeframe": "1m",
    "session": "ETH", "timezone": "UTC", "calendarId": "benchmark-sequence",
    "calendarVersion": "v1", "adjustmentMethod": "none", "dataVersion": "seed-20261010-v1",
    "timestampLabel": "end", "snapshotMode": "point_in_time",
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def source_hashes():
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCE_FILES}


def percentile(values, quantile):
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summary_ns(values, unit="operations"):
    if not values:
        return {"count": 0}
    return {
        "count": len(values), "p50_ms": percentile(values, 0.50) / 1e6,
        "p95_ms": percentile(values, 0.95) / 1e6, "p99_ms": percentile(values, 0.99) / 1e6,
        "min_ms": min(values) / 1e6, "max_ms": max(values) / 1e6,
        "mean_ms": statistics.fmean(values) / 1e6,
        f"throughput_{unit}_per_second": len(values) * 1e9 / sum(values),
        "total_seconds": sum(values) / 1e9,
    }


def peak_rss_bytes():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss if sys.platform == "darwin" else rss * 1024)


def rows(count):
    rng = random.Random(SEED)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    price = 100.0
    for index in range(count):
        price *= math.exp(rng.gauss(0.0, 0.0002))
        end = (start + timedelta(minutes=index + 1)).isoformat()
        yield {
            "symbol": "BENCH", "contract": "SYNTHETIC", "timeframe": "1m",
            "timestamp": end, "end": end, "availableAt": end, "is_closed": True,
            "sessionId": "synthetic-continuous-session", "sequence": index,
            "open": price, "high": price, "low": price, "close": price, "volume": 1,
        }


def cases(default_updates, upper_updates):
    return [
        {"name": "default_all_three", "n": 120, "q": 8, "lag": 3,
         "scales": [8, 12, 20, 30], "updates": default_updates, "indicators": "all"},
        {"name": "published_upper_n_and_scale_count", "n": 9999, "q": 8, "lag": 3,
         "scales": UPPER_SCALES, "updates": upper_updates, "indicators": "all"},
        {"name": "published_upper_q_boundary", "n": 9999, "q": 9998, "lag": None,
         "scales": [], "updates": upper_updates, "indicators": "vr"},
    ]


def environment():
    packages = {}
    for name in ("ati-shared-sdk", "numpy", "pandas", "pydantic", "pytest", "exchange-calendars"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = "not installed as distribution"
    cpu = "unknown"
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    cgroup = {}
    for name in ("cpu.max", "memory.max"):
        path = Path("/sys/fs/cgroup") / name
        if path.exists():
            cgroup[name] = path.read_text().strip()
    try:
        affinity = sorted(os.sched_getaffinity(0))
    except AttributeError:
        affinity = None
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    return {
        "python": sys.version, "executable": sys.executable, "platform": platform.platform(),
        "machine": platform.machine(), "cpuModel": cpu, "logicalCpuCount": os.cpu_count(),
        "affinity": affinity, "cgroupLimits": cgroup, "packages": packages,
        "execution": "One sequential Python worker at a time; no parallel indicator execution",
        "threadEnvironment": {name: os.environ.get(name) for name in THREAD_ENV},
        "gcEnabled": gc.isenabled(), "pythonHashSeed": os.environ.get("PYTHONHASHSEED"), "gitHead": commit,
        "gitHeadIsBuildIdentity": False,
        "buildIdentity": "Working-tree SHA-256 manifest; git HEAD may precede uncommitted implementation",
    }


def worker(case, mode):
    # Import the same implementation in both modes so import-time RSS is comparable.
    from ati_shared_sdk.common.strategy_semantics.regime_indicators import (
        VR_NAME, ACF_NAME, DFA_NAME, NUMERIC_POLICY, CONTRACT_VERSION, ALGORITHM_VERSION,
    )
    from ati_shared_sdk.common.strategy_semantics.regime_runtime import RegimeRuntime
    from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
    from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
    spec = [{"name": VR_NAME, "parameters": {"n": case["n"], "q": case["q"]}}]
    if case["indicators"] == "all":
        spec.extend([
            {"name": ACF_NAME, "parameters": {"n": case["n"], "lag": case["lag"]}},
            {"name": DFA_NAME, "parameters": {"n": case["n"], "scales": case["scales"]}},
        ])
    total = case["n"] + 1 + case["updates"]
    result = {
        "mode": mode, "case": case, "priceBars": total, "symbolCount": 1,
        "scaleCount": len(case["scales"]), "lagBars": 0, "dataConfig": DATA_CONFIG,
        "dataPolicy": {"sessionBoundary": "reset", "unexpectedGapPolicy": "reset"},
        "contractVersion": CONTRACT_VERSION, "algorithmImplementationVersion": ALGORITHM_VERSION,
        "numericPolicy": NUMERIC_POLICY, "sourceSha256Before": source_hashes(),
        "processPeakRssBeforeWorkBytes": peak_rss_bytes(),
    }
    digest = hashlib.sha256()
    if mode in {"disabled_executor", "enabled_executor"}:
        from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
        items = []
        if mode == "enabled_executor":
            for entry in spec:
                item = deepcopy(INDICATOR_REGISTRY.resolve(entry["name"], ALGORITHM_VERSION).definition.default_instance())
                item["parameters"].update(entry["parameters"], dataConfig=dict(DATA_CONFIG))
                items.append(item)
        config = {"version": "indicator_pack.v3", "computations": items}
        start = time.perf_counter_ns()
        plan = ComputationCompiler().compile(config)
        result["compile_ms"] = (time.perf_counter_ns() - start) / 1e6
        batch = list(rows(total))
        for row in batch:
            digest.update(canonical(row))
        times = []
        # A full upper-limit enabled batch includes the expensive cold warmup.
        # Report its single observed duration, never pretend it estimates tails.
        repetitions = 1 if items else 5
        for _ in range(repetitions):
            start = time.perf_counter_ns()
            output = ComputationExecutor().execute(plan, batch, variables={}, node_config=config)
            times.append(time.perf_counter_ns() - start)
            assert len(output.feature_rows) == total
            if items:
                fields = [item["outputs"]["evidence"] for item in items]
                valid = [all(row[field]["status"] == "valid" and row[field]["value"] is not None for field in fields)
                         for row in output.feature_rows]
                assert valid.index(True) == case["n"] and sum(valid) == case["updates"] + 1
                result["firstValidPricePosition"] = valid.index(True) + 1
                result["validOutputsIncludingFirstValid"] = sum(valid)
                result["evidenceFields"] = fields
                result["lastOutputSha256"] = hashlib.sha256(canonical(output.feature_rows[-1])).hexdigest()
                result["featureCount"] = len(output.feature_names)
                result["requiredBars"] = result["firstValidPricePosition"]
            else:
                assert not output.feature_names
            result["processPeakRssWithOutputBytes"] = peak_rss_bytes()
            del output
        result["batchLatency"] = summary_ns(times, "batches")
        result["batchDurationSamplesMs"] = [value / 1e6 for value in times]
        result["medianThroughputBarsPerSecond"] = total * 1e9 / statistics.median(times)
        result["baselineDefinition"] = (
            "Actual ComputationExecutor with all three registered regime kernels, full evidence ports and one complete cold batch"
            if items else
            "Actual ComputationExecutor with an empty indicator_pack.v3; zero computations, five full-batch repeats, no RegimeRuntime instance"
        )
        result["retainsBatchInputAndOutput"] = True
    else:
        start = time.perf_counter_ns()
        runtime = RegimeRuntime(spec, DATA_CONFIG)
        result["initialize_ms"] = (time.perf_counter_ns() - start) / 1e6
        stream = iter(rows(total + 1))
        warmup_ns, all_push_ns, rolling_ns = 0, 0, []
        valid_count, invalid_count = 0, 0
        first_valid = None
        stream_start = time.perf_counter_ns()
        for index in range(total):
            row = next(stream)
            digest.update(canonical(row))
            start = time.perf_counter_ns()
            output = runtime.push(row)
            elapsed = time.perf_counter_ns() - start
            all_push_ns += elapsed
            valid = all(item["status"] == "valid" and item["value"] is not None for item in output.values())
            if valid:
                valid_count += 1
                if first_valid is None:
                    first_valid = index
                    result["firstValid"] = {"zeroBasedBarIndex": index, "pricePosition": index + 1, "push_ms": elapsed / 1e6}
                else:
                    rolling_ns.append(elapsed)
            else:
                invalid_count += 1
                warmup_ns += elapsed
        result["streamWallSecondsIncludingGenerationHashingAndChecks"] = (time.perf_counter_ns() - stream_start) / 1e9
        assert first_valid == case["n"], (first_valid, output)
        assert len(rolling_ns) == case["updates"]
        result.update({
            "warmup": {"barsBeforeFirstValid": invalid_count, "pushSeconds": warmup_ns / 1e9},
            "rollingValidUpdates": summary_ns(rolling_ns, "bars"), "validOutputsIncludingFirstValid": valid_count,
            "totalPushSeconds": all_push_ns / 1e9, "totalPushThroughputBarsPerSecond": total * 1e9 / all_push_ns,
            "finalOutputSha256": hashlib.sha256(canonical(output)).hexdigest(),
            "parameterHashes": runtime.parameter_hashes, "configHash": runtime.config_hash,
            "lastValues": {name: output[name]["value"] for name in output},
            "retainsOutputHistory": False, "processPeakRssAfterStreamBytes": peak_rss_bytes(),
        })
        checkpoint_times, restore_times, serialize_times = [], [], []
        for _ in range(5):
            start = time.perf_counter_ns()
            checkpoint = runtime.checkpoint()
            checkpoint_times.append(time.perf_counter_ns() - start)
            start = time.perf_counter_ns()
            payload = canonical(checkpoint)
            serialize_times.append(time.perf_counter_ns() - start)
            restored = RegimeRuntime(spec, DATA_CONFIG)
            start = time.perf_counter_ns()
            restored.restore(json.loads(payload))
            restore_times.append(time.perf_counter_ns() - start)
        next_row = next(stream)
        expected = runtime.push(next_row)
        start = time.perf_counter_ns()
        actual = restored.push(next_row)
        resume_ns = time.perf_counter_ns() - start
        assert actual == expected, "Checkpoint next-push output diverged"
        result["checkpoint"] = {
            "checkpointCreate": summary_ns(checkpoint_times), "jsonSerialize": summary_ns(serialize_times),
            "jsonParseAndRestore": summary_ns(restore_times), "serializedBytes": len(payload),
            "restoredNextPush_ms": resume_ns / 1e6, "restoredNextPushMatchesExactly": True,
            "retainedReturns": len(checkpoint["returns"]), "retainedEventIdentities": len(checkpoint["seenEvents"]),
            "lagBufferLengths": {name: len(buffer) for name, buffer in checkpoint["lagBuffers"].items()},
            "note": "Restore timings include JSON parse and compatibility/integrity validation, excluding constructor and imports; one extra row is solely for equality verification",
        }
    result["inputSha256"] = digest.hexdigest()
    result["processPeakRssBytes"] = peak_rss_bytes()
    result["sourceSha256After"] = source_hashes()
    result["sourceUnchangedDuringCase"] = result["sourceSha256Before"] == result["sourceSha256After"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--default-updates", type=int, default=1000)
    parser.add_argument("--upper-updates", type=int, default=32)
    parser.add_argument("--case", choices=[item["name"] for item in cases(1, 1)])
    parser.add_argument("--worker", choices=["enabled_stream", "disabled_executor", "enabled_executor"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.default_updates < 1 or args.upper_updates < 1:
        parser.error("update counts must be positive")
    selected = [case for case in cases(args.default_updates, args.upper_updates) if not args.case or case["name"] == args.case]
    if args.worker:
        if len(selected) != 1:
            parser.error("worker requires exactly one --case")
        print(json.dumps(worker(selected[0], args.worker), allow_nan=False))
        return
    for name in THREAD_ENV:
        os.environ[name] = "1"
    os.environ["PYTHONHASHSEED"] = "0"
    report = {
        "reportVersion": "regime_benchmark.v1", "measuredAtUtc": datetime.now(timezone.utc).isoformat(),
        "environment": environment(), "seed": SEED,
        "inputGenerator": "Python random.Random(seed).gauss(0, 0.0002); price *= exp(draw), initial 100; generator v1",
        "inputInterpretation": "Synthetic one-symbol nondegenerate contiguous closed 1-minute bars in one explicitly synthetic session; no exchange-calendar or market-data claims",
        "clock": "time.perf_counter_ns", "percentiles": "Linear interpolation at (count-1)*p; upper-limit tails have only 32 samples",
        "memoryMeasurement": "Fresh subprocess resource.getrusage(RUSAGE_SELF).ru_maxrss, including interpreter, imports, live runtime and checkpoint/recovery; Linux KiB converted to bytes; tracing disabled",
        "limitations": [
            "Measured development working tree, not a deployed or approved release",
            "Shared virtualized machine; no CPU isolation, multiple production symbols or concurrency tested",
            "Default and upper cases use 1000 and 32 rolling updates unless explicitly overridden; short upper-tail estimates are descriptive",
            "Compare enabled_executor and disabled_executor on identical inputs; streaming push is a different interface and is reported separately",
            "Enabled full batch is measured once (cold warmup included); disabled batch five times. Single enabled timing is not a latency distribution",
            "No pre-change executor comparison is implied; regression/disabled overhead acceptance remains a separate review",
            "Peak RSS is process high-water, not deep-size retained state; checkpoint repeats may raise allocator high-water",
        ],
        "performanceAcceptance": {"status": "pending_developer_review", "approvedBudget": None, "slaClaim": None},
        "command": "PYTHONPATH=../deps:src python3 " + " ".join(sys.argv),
        "scriptSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "measurements": [],
    }
    for case in selected:
        modes = ("disabled_executor", "enabled_executor", "enabled_stream") if case["indicators"] == "all" else ("disabled_executor", "enabled_stream")
        for mode in modes:
            print(f"Measuring {case['name']} {mode}", file=sys.stderr, flush=True)
            command = [sys.executable, str(Path(__file__).resolve()), "--worker", mode, "--case", case["name"],
                       "--default-updates", str(args.default_updates), "--upper-updates", str(args.upper_updates)]
            output = subprocess.check_output(command, cwd=ROOT, env=os.environ, text=True)
            report["measurements"].append(json.loads(output))
    report["batchComparisons"] = []
    for case in selected:
        measurements = {item["mode"]: item for item in report["measurements"] if item["case"]["name"] == case["name"]}
        if "enabled_executor" not in measurements:
            continue
        enabled, disabled = measurements["enabled_executor"], measurements["disabled_executor"]
        assert enabled["inputSha256"] == disabled["inputSha256"] == measurements["enabled_stream"]["inputSha256"]
        enabled_ms, disabled_ms = enabled["batchLatency"]["p50_ms"], disabled["batchLatency"]["p50_ms"]
        report["batchComparisons"].append({
            "case": case["name"], "sameInputSha256": enabled["inputSha256"],
            "enabledObservedBatchMs": enabled_ms, "disabledMedianBatchMs": disabled_ms,
            "enabledMinusDisabledMedianMs": enabled_ms - disabled_ms,
            "enabledToDisabledDurationRatio": enabled_ms / disabled_ms,
            "enabledPeakRssBytes": enabled["processPeakRssBytes"],
            "disabledPeakRssBytes": disabled["processPeakRssBytes"],
            "interpretation": "Full computation+evidence workload comparison; not a pre-change regression comparison or approved budget",
        })
    manifests = [item[key] for item in report["measurements"] for key in ("sourceSha256Before", "sourceSha256After")]
    report["sourceUnchangedAcrossRun"] = all(manifest == manifests[0] for manifest in manifests)
    data = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(data)
        print(f"Wrote {args.output}; source unchanged: {report['sourceUnchangedAcrossRun']}", file=sys.stderr)
    else:
        print(data)
    if not report["sourceUnchangedAcrossRun"]:
        raise SystemExit("Source changed during measurement; report is marked invalid for build-specific acceptance. Rerun after edits stop.")


if __name__ == "__main__":
    main()
