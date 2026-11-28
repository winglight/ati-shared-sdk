"""Drive the manual, sequential local container comparison and retain every sample."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess
import time

from compare import compare, sha256

HERE = Path(__file__).resolve().parent
PIN = json.loads((HERE / "baseline.json").read_text())


def snapshot_digest(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"unexpected symlink in frozen snapshot: {path}")
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(b"\0")
            digest.update(bytes.fromhex(sha256(path)))
    return digest.hexdigest()


def volume(host, path, *, read_only=True):
    return ["--mount", f"type=bind,src={host.resolve()},dst={path}" + (",readonly" if read_only else "")]


def run(engine, mode, fixture, output, sdk, cloud, binary):
    output.mkdir()
    cmd = [
        "docker", "run", "--rm", "--network", "none", "--cpus", str(PIN["cpuLimit"]),
        "--memory", PIN["memoryLimit"], "--memory-swap", PIN["memoryLimit"],
        *volume(HERE, "/validation"), *volume(fixture, "/fixture"),
        *volume(output, "/output", read_only=False),
    ]
    if engine == "python":
        cmd += [
            *volume(sdk, "/sdk"), *volume(cloud, "/cloud"),
            "-e", "PYTHONPATH=/sdk/src:/cloud/backend/src",
            "-e", f"ATI_BASELINE_SDK={PIN['sdkCommit']}",
            "-e", f"ATI_BASELINE_CLOUD={PIN['cloudCommit']}",
        ]
    else:
        cmd += volume(binary, "/ati-replay-prototype")
    cmd += ["--entrypoint", "python", PIN["runtimeImage"], "/validation/measure.py", engine, mode]

    started = time.monotonic()
    with (output / "container.log").open("x") as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
    measurement_path = output / "result" / "measurement.json"
    measurement = json.loads(measurement_path.read_text())
    measurement["elapsedIncludingDockerSeconds"] = time.monotonic() - started
    print(json.dumps(measurement), flush=True)
    return measurement


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--sdk-snapshot", type=Path, required=True)
    parser.add_argument("--cloud-snapshot", type=Path, required=True)
    parser.add_argument("--rust-bin", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=PIN["performanceRepetitions"])
    parser.add_argument("--case", choices=("long", "short", "zero"), default="long")
    args = parser.parse_args()
    if args.repeats < 1:
        raise ValueError("repeats must be positive")
    fixture_digest = sha256(args.fixture / "manifest.json")
    if fixture_digest != PIN[f"{args.case}ManifestSha256"]:
        raise ValueError("input does not match the pinned manifest for this case")
    for name, snapshot in (("sdk", args.sdk_snapshot), ("cloud", args.cloud_snapshot)):
        if snapshot_digest(snapshot) != PIN[f"{name}SnapshotSha256"]:
            raise ValueError(f"{name} source snapshot does not match the frozen baseline")
    binary_digest = sha256(args.rust_bin)
    args.output.mkdir(parents=True, exist_ok=False)
    trials = []
    for index in range(args.repeats):
        for mode in ("backtest", "simulation"):
            pair = args.output / f"{index + 1:02d}-{mode}"
            pair.mkdir()
            order = ("python", "rust") if index % 2 == 0 else ("rust", "python")
            recorded = {
                engine: run(engine, mode, args.fixture, pair / engine,
                            args.sdk_snapshot, args.cloud_snapshot, args.rust_bin)
                for engine in order
            }
            parity = compare(args.fixture, pair / "python" / "result", pair / "rust" / "result", mode)
            sample = {"number": index + 1, "mode": mode, "order": order, "parity": parity, **recorded}
            (pair / "comparison.json").write_text(json.dumps(sample, indent=2))
            if not parity["matched"]:
                raise ValueError(f"{mode} replay mismatch: {parity['firstDifference']}")
            trials.append(sample)

    summary = {}
    for mode in ("backtest", "simulation"):
        items = [sample for sample in trials if sample["mode"] == mode]
        for engine in ("python", "rust"):
            for artifact in ("reportSha256", "eventsSha256"):
                if len({sample[engine][artifact] for sample in items}) != 1:
                    raise ValueError(f"{mode} {engine} is not reproducible across repetitions: {artifact}")
        py = median(sample["python"]["elapsedSeconds"] for sample in items)
        rust = median(sample["rust"]["elapsedSeconds"] for sample in items)
        summary[mode] = {
            "pythonMedianSeconds": py,
            "rustMedianSeconds": rust,
            "speedup": py / rust,
            "targetMet": args.case == "long" and len(items) >= PIN["performanceRepetitions"]
            and py / rust >= PIN["speedupTarget"],
            "parity": items[0]["parity"],
        }
    report = {"pin": PIN, "case": args.case, "fixtureSha256": fixture_digest, "rustSha256": binary_digest,
              "summary": summary, "trials": trials}
    (args.output / "summary.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
