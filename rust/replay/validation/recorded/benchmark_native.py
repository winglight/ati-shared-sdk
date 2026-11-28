"""Compare fresh hybrid and single-process Rust report commands."""

import argparse
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import perf_counter

from compare import REPORT_OBSERVABILITY, check_report_trace, first_diff
from freeze import digest


def run_case(command, output):
    started = perf_counter()
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
    report = json.loads((output / "studio-report.json").read_text())
    trades = json.loads((output / "trades.json").read_text())
    spent = perf_counter() - started
    return spent, report, trades


def benchmark(fixture, output, hybrid_script, hybrid_bin, native_bin, repeats):
    input_digest = digest(fixture / "manifest.json")
    if input_digest != "68277c78a1f7dd64f8a645e26900b3014446ee58598b151102b618df16a4f70e":
        raise ValueError("benchmark requires the frozen BBE75 workload")
    output.mkdir(parents=True, exist_ok=False)
    modes = {}
    for mode in ("backtest", "simulation"):
        samples = []
        for run in range(repeats):
            order = ("hybrid", "native") if run % 2 == 0 else ("native", "hybrid")
            result = {}
            for engine in order:
                destination = output / f"{mode}-{run + 1}-{engine}"
                if engine == "hybrid":
                    command = [sys.executable, str(hybrid_script), str(fixture), str(destination), mode,
                               "--rust-bin", str(hybrid_bin), "--report-only"]
                else:
                    command = [str(native_bin), "bbe75-studio", str(fixture), str(destination), mode,
                               "long", "--report-only"]
                result[engine] = run_case(command, destination)
            hybrid, left, left_trades = result["hybrid"]
            native, right, right_trades = result["native"]
            check_report_trace(left["executionTrace"], right["executionTrace"], 51_058)
            if left["executionTrace"] != right["executionTrace"]:
                raise ValueError(f"{mode} hybrid/native trace mismatch: "
                                 f"{first_diff(left['executionTrace'], right['executionTrace'])}")
            for field in REPORT_OBSERVABILITY:
                left.pop(field, None)
                right.pop(field, None)
            difference = first_diff(left, right) or first_diff(left_trades, right_trades, "trades")
            if difference:
                raise ValueError(f"{mode} report mismatch: {difference}")
            sample = {"order": order, "hybrid": hybrid, "native": native, "reportParity": True,
                      "traceParity": True, "closedTrades": len(right_trades)}
            samples.append(sample)
            print(json.dumps(dict(sample, mode=mode, repetition=run + 1)), flush=True)
        hybrid_median = median(sample["hybrid"] for sample in samples)
        native_median = median(sample["native"] for sample in samples)
        modes[mode] = {"samples": samples, "hybridMedian": hybrid_median, "nativeMedian": native_median,
                       "speedup": hybrid_median / native_median}
    with (output / "benchmark.json").open("x") as stream:
        json.dump({"cold": True, "inputDigest": input_digest, "hybridSha256": digest(hybrid_bin),
                   "hybridScriptSha256": digest(hybrid_script),
                   "hybridProjectorSha256": digest(hybrid_script.with_name("project.py")),
                   "nativeSha256": digest(native_bin), "modes": modes}, stream, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixture", "output", "hybrid_script", "hybrid_bin", "native_bin"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    benchmark(args.fixture, args.output, args.hybrid_script, args.hybrid_bin, args.native_bin, args.repeats)


if __name__ == "__main__":
    main()
