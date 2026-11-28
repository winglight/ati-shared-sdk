"""Alternate local complete-report tasks, keeping cold and warm costs visible."""

import argparse
from pathlib import Path
from statistics import median
import json
import subprocess
import sys
import time

from compare import REPORT_OBSERVABILITY, check_report_trace, first_diff
from freeze import digest
from studio import run_case


def accepted_report(path):
    report = json.loads((path / "studio-report.json").read_text())
    return report, json.loads((path / "trades.json").read_text())


def task(fixture, parent, mode, rust_bin, *, cold, native):
    timer = time.perf_counter()
    if native and rust_bin:
        command = [str(rust_bin.resolve()), "bbe75-studio", str(fixture), str(parent), mode, "long", "--report-only"]
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
    elif cold:
        command = [sys.executable, str(Path(__file__).with_name("studio.py")),
                   str(fixture), str(parent), mode, "--report-only"]
        if rust_bin:
            command += ["--rust-bin", str(rust_bin)]
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
    else:
        run_case(fixture, parent, mode, rust_bin=rust_bin, report_only=True)
    report, trades = accepted_report(parent)
    duration = time.perf_counter() - timer
    measurement = json.loads((parent / "measurement.json").read_text())
    return duration, report, trades, measurement


def benchmark(fixture, output, rust_bin, *, repeats, cold, native=False):
    if digest(fixture / "manifest.json") != "68277c78a1f7dd64f8a645e26900b3014446ee58598b151102b618df16a4f70e":
        raise ValueError("benchmark input is not the preselected recorded workload")
    output.mkdir(parents=True, exist_ok=False)
    aggregate = {}
    for mode in ("backtest", "simulation"):
        timings = []
        for repetition in range(repeats):
            order = ("python", "rust") if repetition % 2 == 0 else ("rust", "python")
            outcomes = {engine: task(fixture, output / f"{mode}-{repetition+1}-{engine}",
                                     mode, rust_bin if engine == "rust" else None, cold=cold, native=native)
                        for engine in order}
            python_seconds, python_report, python_trades, _ = outcomes["python"]
            rust_seconds, rust_report, rust_trades, rust_measurement = outcomes["rust"]
            check_report_trace(python_report["executionTrace"], rust_report["executionTrace"], 51_058)
            for key in REPORT_OBSERVABILITY:
                python_report.pop(key, None)
                rust_report.pop(key, None)
            diff = first_diff(python_report, rust_report) or first_diff(python_trades, rust_trades, "trades")
            if diff:
                raise ValueError(f"{mode} report mismatch: {diff}")
            sample = {"order": order, "python": python_seconds, "rust": rust_seconds,
                      "reportParity": True, "closedTrades": len(rust_trades),
                      "rustAfterImports": rust_measurement["elapsedAfterImports"],
                      "rustReportPhases": rust_measurement["rustReportPhases"]}
            timings.append(sample)
            print(json.dumps(dict(sample, mode=mode, cold=cold, repetition=repetition+1)), flush=True)
        baseline = median(sample["python"] for sample in timings)
        rust = median(sample["rust"] for sample in timings)
        aggregate[mode] = {"samples": timings, "pythonMedian": baseline, "rustMedian": rust,
                           "speedup": baseline / rust, "targetMet": baseline / rust >= 10.0}
    with (output / "benchmark.json").open("x") as stream:
        json.dump({"cold": cold, "reportExecutor": "rust" if native else "python",
                   "inputDigest": digest(fixture / "manifest.json"),
                   "rustSha256": digest(rust_bin), "adapterSha256": digest(Path(__file__).with_name("studio.py")),
                   "projectorSha256": digest(Path(__file__).with_name("project.py")),
                   "modes": aggregate}, stream, indent=2)
    return aggregate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("rust_bin", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cold", action="store_true")
    parser.add_argument("--native", action="store_true", help="Compare frozen Python with a fresh single-process Rust execution and report")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    benchmark(args.fixture, args.output, args.rust_bin, repeats=args.repeats,
              cold=args.cold or args.native, native=args.native)


if __name__ == "__main__":
    main()
