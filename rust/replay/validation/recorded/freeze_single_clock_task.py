"""Run the existing Studio Python task locally and keep its events and report."""

import argparse
import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk
from strategy_studio_service.backtest_runner import StudioBacktestRunner
from strategy_studio_service.backtest_schemas import StudioBacktestRunCreateRequest
from strategy_studio_service.local_native_worker import FrozenStudioContext, _execute_native_packet, json_value
from strategy_studio_service.simulation_runner import StudioSimulationRunner
from strategy_studio_service.simulation_schemas import StudioSimulationRunCreateRequest
from strategy_studio_service.simulation_run_evidence import expected_request_identity

from check_single_clock_signals import read_bars


def packet_for(fixture, workflow, bars, mode):
    manifest = json.loads((fixture / "manifest.json").read_text())
    start = datetime.fromtimestamp(manifest["scoreStart"], UTC).isoformat()
    end = bars[-1]["timestamp"].isoformat()
    run_id = f"local-orb-{mode}"
    timeframe = bars[0]["timeframe"]
    symbol = bars[0]["symbol"]
    tick_size = resolve_min_price_increment(symbol, sec_type=workflow["universeSpec"]["instrumentType"])
    execution = {
        "defaultQuantity": 1,
        "initialCash": 100000,
        "feeProfileId": "fee_profile.ibkr_default.v2",
        "commissionModel": "ibkr",
        "slippageModel": {"type": "fixed_ticks", "ticks": 1, "tickSize": tick_size},
        "flattenAtEnd": True,
        "fillModel": {"type": "next_bar_open"} if mode == "backtest" else "next_bar_open",
    }
    request = {
        "workflowId": workflow["workflowId"], "workflowSnapshot": workflow,
        "symbols": [symbol], "timeframe": timeframe, "timeframes": [timeframe],
        "startTime": start, "endTime": end, "execution": execution,
    }
    summary = {
        "runId": run_id, "workflowId": workflow["workflowId"], "strategyName": workflow["name"],
        "timeframe": timeframe, "timeframes": [timeframe], "status": "running", "progress": 0,
        "createdAt": start, "updatedAt": start,
    }
    if mode == "backtest":
        request["risk"] = {"enabled": True, "mode": "strategy_spec"}
    else:
        summary["templateId"] = "deployment_readiness"
        request["template"] = {"parameterSweep": {"enabled": False}}
    return {"kind": mode.upper(), "runId": run_id, "request": request, "summary": summary}


def seed(database, bars):
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE bars(symbol TEXT, timeframe TEXT, clock INTEGER, body TEXT,"
            " PRIMARY KEY(symbol,timeframe,clock))"
        )
        connection.executemany(
            "INSERT INTO bars VALUES(?,?,?,?)",
            (
                (row["symbol"], row["timeframe"], int(row["timestamp"].timestamp()), json.dumps(json_value(row)))
                for row in bars
            ),
        )


def prepare_report_plan(args, packet, service):
    simulation = args.mode == "simulation"
    model = StudioSimulationRunCreateRequest if simulation else StudioBacktestRunCreateRequest
    request = model.model_validate(packet["request"])
    normalized = request.model_dump(mode="json", by_alias=True)
    plan = {
        "schema": "ati-local-single-clock-studio.v1",
        "kind": args.mode,
        "runId": packet["runId"],
        "request": normalized,
    }
    if simulation or normalized.get("risk", {}).get("enabled") is True:
        plan["riskSpec"] = compile_strategy_v3_risk(service.workflow.runtime_specs.risk_spec)
    if simulation:
        runner = StudioSimulationRunner(service, None)
        [subscription] = runner._derive_bar_subscriptions(service.workflow, request)
        source_start = runner._subscription_history_start(subscription, request, service.workflow)
        plan["inputStart"] = int(source_start.timestamp())
        plan["requestIdentity"] = expected_request_identity(normalized)
    else:
        runner = StudioBacktestRunner(service)
        limit = runner._configured_full_workflow_signal_max_bars()
        estimate = int((request.end_time - request.start_time).total_seconds() / 300) + 1
        windows = (
            runner._virtual_chunk_windows(request, runner._derive_bar_subscriptions(service.workflow, request), limit=limit)
            if estimate > limit > 0 else []
        )
        plan["chart"] = {
            "points": runner._max_report_series_points(),
            "estimatedBars": estimate,
            "windowEnds": [int(end.timestamp()) for _, end in windows],
        }
    (args.output / "studio-plan.json").write_text(json.dumps(plan, ensure_ascii=False, allow_nan=False))


def replay_python(packet, database, stream=None):
    emit = NativeExecutionTrace.emit
    build_report = StudioBacktestRunner._build_report
    backtest_report = None

    def capture_report(runner, run_id, definition):
        nonlocal backtest_report
        report = build_report(runner, run_id, definition)
        backtest_report = json_value(report)
        return report

    def capture_event(trace, kind, *, timestamp=None, source_key=None, **facts):
        emit(trace, kind, timestamp=timestamp, source_key=source_key, **facts)
        if kind in {"SIGNAL", "OPPORTUNITY", "RISK", "ORDER", "ORDER_TERMINAL", "FILL", "EE_DECISION", "EE", "EXIT"}:
            event = {"kind": kind, "timestamp": timestamp, "sourceKey": source_key, "facts": facts}
            stream.write(json.dumps(json_value(event), allow_nan=False) + "\n")

    capture_trace = patch.object(NativeExecutionTrace, "emit", capture_event) if stream is not None else nullcontext()
    with capture_trace, patch.object(StudioBacktestRunner, "_build_report", capture_report):
        result = asyncio.run(_execute_native_packet(packet, database))
    if packet["kind"] == "BACKTEST" and result["report"] is None:
        # The pageable worker releases the report before its completion hook.
        result["report"] = backtest_report
    if not result.get("report"):
        raise ValueError("Studio task completed without a captured report")
    return result


def run(args):
    workflow = json.loads(args.workflow.read_text())
    bars = read_bars(args.fixture, "MNQ", "5m")
    packet = packet_for(args.fixture, workflow, bars, args.mode)
    if args.studio_plan or args.prepare_only:
        key = "monteCarlo" if args.mode == "backtest" else "monteCarloStress"
        packet["request"]["postRunAnalyses"] = {key: {"enabled": False}}
    args.output.mkdir(parents=True)
    (args.output / "request.json").write_text(json.dumps(packet, ensure_ascii=False))
    service = FrozenStudioContext(workflow)
    if args.studio_plan or args.prepare_only:
        prepare_report_plan(args, packet, service)
    if args.prepare_only:
        return
    if args.mode == "simulation":
        runner = StudioSimulationRunner(service, None)
        request = StudioSimulationRunCreateRequest.model_validate(packet["request"])
        [subscription] = runner._derive_bar_subscriptions(service.workflow, request)
        start = runner._subscription_history_start(subscription, request, service.workflow)
        (args.output / "source-start.txt").write_text(f"{int(start.timestamp())}\n")
    with TemporaryDirectory() as directory, (args.output / "events.jsonl").open("x") as stream:
        database = Path(directory) / "fixture.sqlite"
        seed(database, bars)
        result = replay_python(packet, database, stream)
    (args.output / "report.json").write_text(json.dumps(result, ensure_ascii=False, allow_nan=False))
    print(json.dumps({"mode": args.mode, "closedTrades": len(result["report"]["tradeList"])}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("workflow", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("mode", choices=["backtest", "simulation"])
    parser.add_argument("--studio-plan", action="store_true", help="Prepare inputs for local Rust report comparison")
    parser.add_argument("--prepare-only", action="store_true", help="Write the Studio plan and skip Python replay")
    run(parser.parse_args())


if __name__ == "__main__":
    main()
