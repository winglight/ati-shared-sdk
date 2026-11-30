"""Compare the native single-clock decision trace to Studio's Python workflow."""

import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
import json
from pathlib import Path

import pyarrow
from strategy_studio_service.schemas import StrategyStudioWorkflowDefinition
from strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds


def read_bars(fixture, symbol, timeframe):
    width = timedelta(seconds=require_fixed_bar_timeframe_seconds(timeframe))
    result = []
    with pyarrow.ipc.open_stream(str(fixture / f"{timeframe}.arrow")) as stream:
        for batch in stream:
            for row in batch.to_pylist():
                timestamp = datetime.fromtimestamp(row.pop("time"), tz=UTC)
                row.pop("nyCloseSecond")
                result.append({
                    **row,
                    "timestamp": timestamp,
                    "end": timestamp + width,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "is_closed": True,
                })
    return result


async def studio_events(fixture, workflow_path, mode, source_start=None):
    workflow = StrategyStudioWorkflowDefinition.model_validate_json(workflow_path.read_text())
    nodes = {node.type: node for node in workflow.nodes}
    source = nodes["source.market_bars"]
    symbol, timeframe = source.config["symbol"], source.config["timeframe"]
    bars = read_bars(fixture, symbol, timeframe)
    if source_start is not None:
        start = datetime.fromtimestamp(source_start, tz=UTC)
        bars = [bar for bar in bars if bar["timestamp"] >= start]
    engine = StrategyStudioWorkflowEngine()
    variables = {"runtimeMode": "backtest", "symbol": symbol, "timeframe": timeframe}
    if mode == "simulation":
        # The historical simulation worker uses the same historical signal
        # contract with simulationReplay set. Runtime preview keeps only a
        # recent lookback and is not a historical-task reference.
        variables["simulationReplay"] = True
    run = await engine.run(
        workflow,
        inputs={source.node_id: bars},
        variables=variables,
        emit_events=False,
    )
    if run.status != "completed":
        raise ValueError(f"Python workflow failed: {run.error}")
    state = next(node for node in run.node_runs if node.node_id == nodes["feature.state_machine"].node_id)
    config = nodes["feature.indicator_pack"].config
    computed_names = (
        set(config.get("derivedFeatures", {}))
        | {output for feature in config.get("features", []) for output in feature["outputs"]}
        | set(nodes["feature.state_machine"].config.get("exports", {}))
    )
    transitions = defaultdict(list)
    for transition in state.output["trace"]["transitions"]:
        transitions[transition["barIndex"]].append(transition)
    signals = defaultdict(list)
    for signal in run.output["data"]["signals"]:
        signals[signal["barIndex"]].append(signal)
    for row in state.output["data"]["featureRows"]:
        index = row["barIndex"]
        yield {
            "timestamp": row["timestamp"],
            "time": row["time"],
            "barIndex": index,
            "features": {name: row[name] for name in computed_names},
            "transitions": transitions[index],
            "signals": signals[index],
        }


def first_difference(expected, actual, path="row"):
    if isinstance(expected, dict) and isinstance(actual, dict):
        if expected.keys() != actual.keys():
            return f"{path} keys: {sorted(expected.keys() ^ actual.keys())}"
        for key, value in expected.items():
            difference = first_difference(value, actual[key], f"{path}.{key}")
            if difference:
                return difference
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return f"{path} length: expected {len(expected)}, got {len(actual)}"
        for index, (left, right) in enumerate(zip(expected, actual)):
            difference = first_difference(left, right, f"{path}[{index}]")
            if difference:
                return difference
    elif isinstance(expected, bool) != isinstance(actual, bool) or expected != actual:
        return f"{path}: expected {expected!r}, got {actual!r}"
    return None


def epoch(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def project_event(event):
    kind, facts = event["kind"], event["facts"]
    fields = {
        "SIGNAL": ("barIndex", "action", "symbol"),
        "OPPORTUNITY": ("positionOpen", "pendingEntry", "pendingExit", "accountAllowed"),
        "RISK": ("allowed", "ruleId"),
        "ORDER": ("state", "quantity", "orderId"),
        "ORDER_TERMINAL": ("lifecycleState", "appliedEntry", "reason", "orderId"),
        "FILL": ("price", "quantity", "orderId"),
        "EE_DECISION": ("action", "ruleId"),
        "EE": ("reason", "ruleId", "price", "grossPnl", "commission", "netPnl", "orderId", "tradeId", "quantity"),
        "EXIT": ("reason", "ruleId", "price", "grossPnl", "commission", "netPnl", "orderId", "tradeId", "quantity"),
    }
    return [kind, epoch(event["timestamp"]), *(facts.get(key) for key in fields[kind]), event["sourceKey"]]


def check_task(reference, events, trades, observations, data_days):
    with (reference / "events.jsonl").open() as stream:
        python = [project_event(event) for event in map(json.loads, stream)]
    report = json.loads((reference / "report.json").read_text())["report"]
    for label, expected, actual in (
        ("lifecycle", python, events),
        ("closed trades", report["tradeList"], trades),
    ):
        for index, (left, right) in enumerate(zip_longest(expected, actual)):
            difference = first_difference(left, right)
            if difference:
                raise SystemExit(f"{label} {index}: {difference}")
    for key, expected in (
        ("dataDayEquity", report["curves"]["dataDayEquity"]),
        ("dataDayEquityContract", report["dataDayEquityContract"]),
    ):
        difference = first_difference(expected, data_days.get(key), key)
        if difference:
            raise SystemExit(difference)
    account = report.get("accountRuleLedger")
    if account is not None:
        if observations is None:
            raise SystemExit("The Rust simulation produced no account observations.")
        for key in ("advanceCount", "advanceDigest"):
            difference = first_difference(account["coverage"][key], observations[key], key)
            if difference:
                raise SystemExit(difference)
        retained = [entry for entry in account["journal"] if entry["kind"] == "advance"]
        native = [step["row"] for _, step in observations["steps"] if step["kind"] == "advance"]
        difference = first_difference(retained, native, "retainedAccountObservations")
        if difference:
            raise SystemExit(difference)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("workflow", type=Path)
    parser.add_argument("rust_trace", type=Path)
    parser.add_argument("--mode", choices=["backtest", "simulation"], default="backtest")
    parser.add_argument("--python-task", type=Path, help="Frozen Python lifecycle events and complete report")
    args = parser.parse_args()
    start = None
    if args.python_task and args.mode == "simulation":
        start = int((args.python_task / "source-start.txt").read_text())
    expected = [event async for event in studio_events(args.fixture, args.workflow, args.mode, start)]
    counts = Counter()
    events, trades = [], []
    observations = None
    data_days = {}
    with args.rust_trace.open() as stream:
        for index, (python, rust) in enumerate(zip_longest(expected, map(json.loads, stream))):
            if rust is not None and args.python_task:
                events.extend(rust.pop("events"))
                trades.extend(rust.pop("trades"))
                if "accountObservations" in rust:
                    observations = rust.pop("accountObservations")
                if "dataDayEquity" in rust:
                    for key in ("dataDayEquity", "dataDayEquityContract"):
                        data_days[key] = rust.pop(key)
            difference = first_difference(python, rust)
            if difference:
                raise SystemExit(f"Decision bar {index}: {difference}")
            counts["bars"] += 1
            counts["transitions"] += len(rust["transitions"])
            counts.update(signal["action"] for signal in rust["signals"])
    if not counts["bars"]:
        raise SystemExit("The decision comparison requires at least one bar.")
    if args.python_task:
        check_task(args.python_task, events, trades, observations, data_days)
        event_counts = Counter(event[0] for event in events)
        counts.update(
            taskSignals=event_counts.pop("SIGNAL", 0),
            lifecycleEvents=sum(event_counts.values()),
            closedTrades=len(trades),
        )
        if observations is not None:
            counts["accountObservations"] = observations["advanceCount"]
        counts["observedDays"] = len(data_days["dataDayEquity"])
    print(json.dumps({"mode": args.mode, **counts}, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
