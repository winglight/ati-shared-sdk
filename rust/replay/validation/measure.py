"""Measure a single containerized command with the same readback for both engines."""

import hashlib
import json
from pathlib import Path
import resource
import subprocess
import sys
import time


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    engine, mode = sys.argv[1:]
    command = {
        "python": [sys.executable, "/validation/python_baseline.py"],
        "rust": ["/ati-replay-prototype"],
    }[engine]
    # Explicitly warm the same fixture on each side. All task validation,
    # workflow preparation, output writing and report readback are timed.
    digest(Path("/fixture/bars.arrow"))
    started = time.perf_counter()
    subprocess.run([*command, "/fixture", "/output/result", mode], check=True)
    metrics = resource.getrusage(resource.RUSAGE_CHILDREN)
    output = Path("/output/result")
    report_file = output / "report.json"
    report = json.loads(report_file.read_text())
    evidence = {
        "elapsedSeconds": 0.0,
        "cpuSeconds": metrics.ru_utime + metrics.ru_stime,
        "peakChildRssKiB": metrics.ru_maxrss,
        "engine": engine,
        "mode": mode,
        "processedBars": report["processedBars"],
        "reportSha256": digest(report_file),
        "eventsSha256": digest(output / "events.jsonl"),
    }
    evidence["elapsedSeconds"] = time.perf_counter() - started
    (output / "measurement.json").write_text(json.dumps(evidence, indent=2))
    print(json.dumps(evidence), flush=True)


if __name__ == "__main__":
    main()
