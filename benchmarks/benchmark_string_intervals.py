"""Offline, unchanged-graph comparison of half-open string intervals vs original AST batching.

PYTHONPATH=src python benchmarks/benchmark_string_intervals.py exported-workflow.json
The exported graph is read only. Bars are synthetic, never fetched or submitted.
This measures feature execution, not production worker or end-to-end throughput.
"""

import argparse
import hashlib
import json
import statistics
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ati_shared_sdk.common.workflow_runtime import formula_vectorized
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor


def checksum(value):
    result = hashlib.sha256()
    for token in json.JSONEncoder(sort_keys=True, separators=(",", ":")).iterencode(value):
        result.update(token.encode())
    return result.hexdigest()


def original_batching(_node):
    raise formula_vectorized._UnsupportedFormula


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", type=Path)
    parser.add_argument("--rows", type=int, default=4096)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.rows < 1 or args.repeats < 1:
        parser.error("rows and repeats must be positive")
    workflow = json.loads(args.workflow.read_text())
    node = next(node for node in workflow["nodes"] if node["nodeId"] == "clock")
    config = node["config"]
    plan = ComputationCompiler().compile(config)
    symbol = workflow.get("executionProfile", {}).get("symbol") or "MNQ"
    start = datetime(2025, 1, 2, 13, 30, tzinfo=UTC)
    rows = [
        dict(
            symbol=symbol,
            timeframe="1m",
            timestamp=(start + timedelta(minutes=i)).isoformat(),
            open=4000.0 + i % 10,
            high=4002.0 + i % 10,
            low=3998.0 + i % 10,
            close=4001.0 + i % 10,
            volume=20,
        )
        for i in range(args.rows)
    ]
    report = {
        "synthetic": True,
        "rows": args.rows,
        "graphSha256": checksum(workflow),
        "inputSha256": checksum(rows),
        "planFingerprint": plan.fingerprint,
        "modes": {},
    }
    lookup = formula_vectorized._string_intervals
    try:
        for mode, helper in (("baseline", original_batching), ("lookup", lookup)):
            formula_vectorized._string_intervals = helper
            elapsed, cpu, hashes = [], [], []
            for _ in range(args.repeats):
                started = time.perf_counter()
                cpu_start = time.process_time()
                result = ComputationExecutor().execute(
                    plan,
                    rows,
                    variables={"symbol": symbol, "timeframe": "1m", "timezone": "America/New_York"},
                    node_config=config,
                )
                elapsed.append(time.perf_counter() - started)
                cpu.append(time.process_time() - cpu_start)
                hashes.append(checksum(result.feature_rows))
                del result
            assert len(set(hashes)) == 1
            report["modes"][mode] = {
                "seconds": elapsed,
                "medianSeconds": statistics.median(elapsed),
                "cpuSeconds": cpu,
                "outputSha256": hashes[0],
            }
    finally:
        formula_vectorized._string_intervals = lookup
    baseline, optimized = report["modes"].values()
    assert baseline["outputSha256"] == optimized["outputSha256"]
    report["exactParity"] = True
    report["speedup"] = baseline["medianSeconds"] / optimized["medianSeconds"]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
