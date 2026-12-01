"""Compare Studio reports, including the complete business event sequence."""

import argparse
import hashlib
import json
from pathlib import Path

from compare import COMPUTATION_TRACE_KINDS, check_report_trace, first_diff


def empty_legacy_population(report):
    shadow = report.get("runtimeParityShadow") or {}
    layers = {row["layer"]: row for row in (shadow.get("artifact") or {}).get("layers", [])}
    causal = report.get("causalEvidence") or {}
    empty_hash = hashlib.sha256(b"[]").hexdigest()
    return (shadow.get("status") == "captured"
            and not report["tradeList"]
            and bool(causal.get("counts"))
            and all(value == 0 for value in causal["counts"].values())
            and layers.get("riskDecisions", {}).get("evidenceLevel") == "missing"
            and all(layers.get(name, {}).get("itemCount") == 0
                    and layers[name].get("contentHash") == empty_hash
                    for name in ("signals", "orders", "fills", "positions")))


def compare(python, rust, trades):
    reference = dict(python)
    candidate = dict(rust)
    trace = candidate["executionTrace"]
    if reference["executionTrace"] is None and trace is None and all(map(empty_legacy_population, (reference, candidate))):
        observed_bars = reference["window"]["primaryBars"]
        events = 0
    else:
        if reference["executionTrace"] is None or trace is None:
            raise ValueError("comparison requires a retained business trace or proven empty legacy population")
        observed_bars = reference["executionTrace"]["observedBars"]
        events = check_report_trace(reference["executionTrace"], trace, observed_bars)
        for source in (reference["executionTrace"], trace):
            business_count = sum(count for kind, count in source["counts"].items() if kind not in COMPUTATION_TRACE_KINDS)
            if events != business_count:
                raise ValueError("comparison requires the complete business trace")
        if not trace["truncated"]:
            digest = hashlib.sha256()
            for event in trace["events"]:
                digest.update(json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
            if digest.hexdigest() != trace["eventStreamHash"]:
                raise ValueError("Rust trace digest does not match the retained events")
    observability = {}
    for key in ("generatedAt", "engineeringPerformance", "executionTrace", "logs"):
        if key in reference:
            observability[key] = reference.pop(key) != candidate.pop(key)
    if "runtimeBaseline" in reference:
        for report in (reference, candidate):
            if report["runtimeBaseline"]["generatedAt"] != (python if report is reference else rust)["generatedAt"]:
                raise ValueError("runtime baseline timestamp differs from its report")
            report["runtimeBaseline"] = dict(report["runtimeBaseline"])
            report["runtimeBaseline"].pop("generatedAt")
    for report, original in ((reference, python), (candidate, rust)):
        shadow = report.get("runtimeParityShadow")
        if shadow is not None and shadow.get("status") == "captured":
            artifact = dict(shadow["artifact"])
            if artifact.pop("capturedAt") != original["generatedAt"]:
                raise ValueError("runtime parity capture timestamp differs from its report")
            report["runtimeParityShadow"] = {**shadow, "artifact": artifact}
    difference = first_diff(reference, candidate) or first_diff(python["tradeList"], trades, "trades")
    if difference:
        raise ValueError(f"Studio report differs at {difference}")
    return {
        "completeBusinessReport": True,
        "businessEvents": events,
        "closedTrades": len(trades),
        "scoredBars": observed_bars,
        "observabilityDifferences": observability,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("python_report", type=Path, help="Python report JSON or local worker result JSON")
    parser.add_argument("rust_output", type=Path)
    args = parser.parse_args()
    reference = json.loads(args.python_report.read_text())
    report = json.loads((args.rust_output / "studio-report.json").read_text())
    trades = json.loads((args.rust_output / "trades.json").read_text())
    print(json.dumps(compare(reference.get("report", reference), report, trades), indent=2))


if __name__ == "__main__":
    main()
