"""Check native Rust economics, native Studio events, and full Studio reports."""

import argparse
from collections import Counter
from datetime import datetime
from itertools import zip_longest
import json
from pathlib import Path

# These describe the execution backend and wall clock. The full underlying
# economic events are checked separately, including beyond the report trace cap.
REPORT_OBSERVABILITY = ("generatedAt", "engineeringPerformance", "executionTrace")
COMPUTATION_TRACE_KINDS = {"COMPUTATION", "FEATURE_OBSERVATION"}


def epoch(value):
    return int(datetime.fromisoformat(value).timestamp())


def first_diff(a, b, path="$"):
    if type(a) is not type(b) and not (type(a) in (int, float) and type(b) in (int, float)):
        return path, a, b
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return path, sorted(a), sorted(b)
        for key in a:
            diff = first_diff(a[key], b[key], f"{path}.{key}")
            if diff is not None:
                return diff
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}.length", len(a), len(b)
        for index, (x, y) in enumerate(zip(a, b, strict=True)):
            diff = first_diff(x, y, f"{path}[{index}]")
            if diff is not None:
                return diff
        return None
    return None if a == b else (path, a, b)


def lines(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def native_projection(row, trades):
    kind = row["kind"]
    if kind == "BAR":
        ts, cash, equity, holding, pending, _filled_day_counts = row["state"]
        if holding is not None:
            holding[3] = epoch(holding[3])
        return [kind, epoch(ts), cash, equity, holding, pending]
    time = epoch(row["timestamp"])
    facts = row["facts"]
    match kind:
        case "FILL":
            return [kind, time, facts["price"]]
        case "ORDER_TERMINAL":
            return [kind, time, facts["lifecycleState"], facts["appliedEntry"]]
        case "SIGNAL":
            return [kind, time, facts["action"]]
        case "EE_DECISION":
            return [kind, time, facts["action"]]
        case "OPPORTUNITY":
            return [kind, time, *(facts[field] for field in ("positionOpen", "pendingEntry", "pendingExit", "accountAllowed"))]
        case "RISK":
            return [kind, time, facts["allowed"]]
        case "ORDER":
            return [kind, time, facts["state"], facts["quantity"]]
        case "EE" | "EXIT":
            trade = trades[facts["tradeId"]]
            return [kind, time, *(facts[field] for field in ("reason", "price", "grossPnl", "commission", "netPnl")),
                    epoch(trade["entryTime"]), trade["entryPrice"], trade["mae"], trade["mfe"]]
        case _:
            raise ValueError(f"unexpected economic event: {kind}")


def compare_lines(left, right, label):
    count = 0
    for count, (a, b) in enumerate(zip_longest(left, right), 1):
        diff = first_diff(a, b, f"{label}[{count}]")
        if diff:
            return {"matched": False, "firstDifference": diff}
    if count == 0:
        raise ValueError(f"missing evidence: {label}")
    return {"matched": True, "count": count}


def check_report_trace(reference, candidate, scored_bars):
    for field in ("schemaVersion", "runId", "coverage", "sourceWindowCompleteness", "limit", "truncated"):
        if reference[field] != candidate[field]:
            raise ValueError(f"report trace differs at {field}")

    def business_trace(trace):
        count, limit = trace["eventCount"], trace["limit"]
        if (trace["observedBars"] != scored_bars or not trace["finalChunkObserved"]
                or count != sum(trace["counts"].values()) or len(trace["events"]) != min(count, limit)
                or trace["truncated"] != (count > limit)):
            raise ValueError("incomplete report trace")
        counts = {key: value for key, value in trace["counts"].items() if key not in COMPUTATION_TRACE_KINDS}
        events = [{key: value for key, value in event.items() if key != "sequence"}
                  for event in trace["events"] if event["kind"] not in COMPUTATION_TRACE_KINDS]
        return counts, events

    reference_counts, reference_events = business_trace(reference)
    candidate_counts, candidate_events = business_trace(candidate)
    common_size = min(len(reference_events), len(candidate_events))
    if reference_counts != candidate_counts or first_diff(reference_events[:common_size], candidate_events[:common_size]):
        raise ValueError("report trace shows different business events")
    return common_size


def compare(reference, candidate):
    before = json.loads((reference / "measurement.json").read_text())
    after = json.loads((candidate / "measurement.json").read_text())
    for key in ("inputDigest", "mode", "scoredBars", "reportFields"):
        if before[key] != after[key]:
            raise ValueError(f"reports do not share {key}")
    left_report = json.loads((reference / "studio-report.json").read_text())
    right_report = json.loads((candidate / "studio-report.json").read_text())
    trades = json.loads((reference / "trades.json").read_text())
    by_id = {trade["tradeId"]: trade for trade in trades}
    left_events = reference / "events.jsonl"
    native = compare_lines((native_projection(row, by_id) for row in lines(left_events)),
                           lines(candidate / "rust-features/economics.jsonl"), "nativeRustEconomics")
    events = compare_lines(lines(left_events), lines(candidate / "events.jsonl"), "studioEvents")
    signals = compare_lines(lines(reference / "signals.jsonl"), lines(candidate / "signals.jsonl"), "signals")
    trace_event_count = check_report_trace(left_report["executionTrace"], right_report["executionTrace"], before["scoredBars"])
    excluded = {}
    for key in REPORT_OBSERVABILITY:
        if key in left_report:
            old = left_report.pop(key)
            new = right_report.pop(key)
            excluded[key] = old != new
    report_difference = first_diff(left_report, right_report)
    full_trade_difference = first_diff(trades, json.loads((candidate / "trades.json").read_text()), "trades")
    return {
        "mode": before["mode"],
        "inputDigest": before["inputDigest"],
        "scoredBars": before["scoredBars"],
        "signalParity": signals,
        "studioEventParity": events,
        "nativeRustEconomicsParity": native,
        "studioReportParity": report_difference is None,
        "studioReportFirstDifference": report_difference,
        "studioReportObservability": excluded,
        "matchedReportTracePrefix": trace_event_count,
        "fullTradeListParity": full_trade_difference is None,
        "fullTradeListFirstDifference": full_trade_difference,
        "eventCounts": dict(Counter(row["kind"] for row in lines(left_events))),
        "timingAfterImports": {"python": before["elapsedAfterImports"], "rustWithStudio": after["elapsedAfterImports"]},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    report = compare(args.reference, args.candidate)
    print(json.dumps(report, indent=2))
    return 0 if all((report["signalParity"]["matched"], report["studioEventParity"]["matched"],
                     report["nativeRustEconomicsParity"]["matched"], report["studioReportParity"],
                     report["fullTradeListParity"])) else 1


if __name__ == "__main__":
    raise SystemExit(main())
