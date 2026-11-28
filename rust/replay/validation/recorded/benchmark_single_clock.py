"""Time fresh Studio report processes after preparing identical source data."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import perf_counter


def baseline(packet_path, database, output):
    from freeze_single_clock_task import replay_python

    packet = json.loads(packet_path.read_text())
    result = replay_python(packet, database)["report"]
    output.mkdir()
    (output / "studio-report.json").write_text(json.dumps(result, ensure_ascii=False, allow_nan=False))
    (output / "trades.json").write_text(json.dumps(result["tradeList"], ensure_ascii=False, allow_nan=False))


def readback(destination):
    return (
        json.loads((destination / "studio-report.json").read_text()),
        json.loads((destination / "trades.json").read_text()),
    )


def benchmark(args):
    from check_single_clock_report import compare
    from freeze_single_clock_task import read_bars, seed

    args.output.mkdir()
    database = args.output / "fixture.sqlite"
    seed(database, read_bars(args.fixture, "MNQ", "5m"))
    results = {}
    for mode, reference in (("backtest", args.python_backtest), ("simulation", args.python_simulation)):
        samples = []
        for index in range(args.repeats):
            order = ("python", "rust") if index % 2 == 0 else ("rust", "python")
            timings, outcomes = {}, {}
            for lane in order:
                target = args.output / f"{mode}-{index+1}-{lane}"
                command = (
                    [str(args.rust_bin.resolve()), "single-clock-studio", str(args.fixture), str(args.workflow),
                     str(reference / "studio-plan.json"), str(target), "--report-only"]
                    if lane == "rust" else
                    [sys.executable, __file__, "_baseline", str(reference / "request.json"), str(database), str(target)]
                )
                start = perf_counter()
                subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
                outcomes[lane] = readback(target)
                timings[lane] = perf_counter() - start
            parity = compare(outcomes["python"][0], *outcomes["rust"])
            samples.append(timings)
            print(json.dumps({"mode": mode, "repetition": index + 1, **timings, **parity}), flush=True)
        python = median(row["python"] for row in samples)
        rust = median(row["rust"] for row in samples)
        results[mode] = {"samples": samples, "pythonMedian": python, "rustMedian": rust,
                         "speedup": python / rust, "targetMet": python / rust >= 10}
    measurement = {
        "cold": True,
        "rustSha256": hashlib.sha256(args.rust_bin.read_bytes()).hexdigest(),
        "inputSha256": hashlib.sha256((args.fixture / "5m.arrow").read_bytes()).hexdigest(),
        "modes": results,
    }
    (args.output / "benchmark.json").write_text(json.dumps(measurement, indent=2) + "\n")


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "_baseline":
        baseline(*map(Path, sys.argv[2:]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("fixture", "workflow", "python_backtest", "python_simulation", "rust_bin", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    benchmark(args)


if __name__ == "__main__":
    main()
