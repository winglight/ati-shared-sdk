"""Require exact equality of both local execution projections, in event order."""

import argparse
from collections import Counter
import hashlib
from itertools import zip_longest
import json
import math
from pathlib import Path


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def mismatch(left, right, field="$"):
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return field, sorted(left.keys()), sorted(right.keys())
        for key in left:
            difference = mismatch(left[key], right[key], f"{field}.{key}")
            if difference:
                return difference
        return None
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return f"{field}.length", len(left), len(right)
        for index, (a, b) in enumerate(zip(left, right, strict=True)):
            difference = mismatch(a, b, f"{field}[{index}]")
            if difference:
                return difference
        return None
    if type(left) in {int, float} and type(right) in {int, float}:
        if left == right and math.isfinite(left) and math.isfinite(right):
            return None
    elif type(left) is type(right) and left == right:
        return None
    return field, left, right


def compare(fixture, python_output, rust_output, mode):
    manifest_file = fixture / "manifest.json"
    manifest = json.loads(manifest_file.read_text())
    digest = sha256(manifest_file)
    left_report = json.loads((python_output / "report.json").read_text())
    right_report = json.loads((rust_output / "report.json").read_text())
    for report in (left_report, right_report):
        if (report["inputDigest"], report["mode"], report["processedBars"]) != (
            digest, mode, manifest["rowCount"],
        ):
            raise ValueError("invalid result identity or coverage")

    counts = Counter()
    previous = None
    with (python_output / "events.jsonl").open() as left, (rust_output / "events.jsonl").open() as right:
        for index, (a, b) in enumerate(zip_longest(left, right), 1):
            parsed_a, parsed_b = [(None if line is None else json.loads(line)) for line in (a, b)]
            difference = mismatch(parsed_a, parsed_b, f"event[{index}]")
            if difference:
                field, left_value, right_value = difference
                return {"matched": False, "firstDifference": {
                    "field": field, "python": left_value, "rust": right_value, "previousEvent": previous,
                }}
            if parsed_a[0] == "BAR":
                expected = manifest["start"] + counts["BAR"] * manifest["barSeconds"]
                if parsed_a[1] != expected or len(parsed_a) != 7:
                    raise ValueError(f"missing native feature or invalid clock at {expected}")
            counts[parsed_a[0]] += 1
            previous = parsed_a
    if counts["BAR"] != manifest["rowCount"]:
        raise ValueError("missing BAR evidence")
    difference = mismatch(left_report, right_report, "report")
    if difference:
        field, left_value, right_value = difference
        return {"matched": False, "firstDifference": {"field": field, "python": left_value, "rust": right_value}}
    trades = len(left_report["trades"])
    if counts["EE"] + counts["EXIT"] != trades or counts["FILL"] != trades:
        raise ValueError("execution evidence does not reconcile with trade population")
    return {
        "matched": True,
        "mode": mode,
        "manifestSha256": digest,
        "events": dict(counts),
        "totalEvents": sum(counts.values()),
        "trades": trades,
        "endingCash": left_report["endingCash"],
        "maxDrawdownPct": left_report["maxDrawdownPct"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("python_output", type=Path)
    parser.add_argument("rust_output", type=Path)
    parser.add_argument("mode", choices=("backtest", "simulation"))
    args = parser.parse_args()
    result = compare(args.fixture, args.python_output, args.rust_output, args.mode)
    print(json.dumps(result, indent=2))
    return 0 if result["matched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
