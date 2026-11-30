"""Compare the source-owned Pine baseline and native report in a local Redis fixture."""
import argparse
import asyncio
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

import pyarrow as pa
from redis.asyncio import Redis

from ati_shared_sdk.common.canonical_json import canonical_hash
from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
from ati_shared_sdk.common.market_data.session_grid import session_bar_starts
from ati_shared_sdk.common.source_execution_contract import (
    SOURCE_CODE_HASH, SOURCE_HASH, SourceExecutionContract, SourceExecutionHistoryBinding, build_source_execution_ee_rule,
)
from ati_shared_sdk.common.source_execution_fees import freeze_source_fee_override
from ati_shared_sdk.common.source_scoring import SourceScoringContract
from check_single_clock_worker import PreparedData, compare, execute, first_diff, studio, transport_receipt
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace
from freeze_single_clock_task import packet_for, read_bars


SDK = Path(__file__).resolve().parents[4]
STEP = timedelta(minutes=5)


def certified_schedule(variant):
    origin = datetime(2019, 5, 6, 22, tzinfo=UTC)
    end = datetime(2019, 5, 13 if variant == "closed" else 10, 21, tzinfo=UTC)
    return origin, end


def certified_coverage(origin, end, sha):
    accumulator = SessionCoverageAccumulator(
        symbol="MNQ", timeframe="5m", instrument_id="future.MNQ",
        calendar_code="CME_FUTURES", session="ETH", timezone_name="America/New_York",
        start=origin, end=end, source_version=f"recorded-{sha}", source_manifest=sha,
    )
    sessions = accumulator.calendar_sessions()
    labels = [label for session in sessions for label in session_bar_starts(session, STEP, start=origin, end=end)]
    accumulator.add_timestamps(labels)
    return {
        "schemaVersion": "source-score-calendar.v1", "datasetKey": "MNQ|5m", "session": "ETH",
        "timezone": "America/New_York", "window": {"startTime": origin.isoformat(), "endTime": end.isoformat()},
        "sourceIdentity": {"sourceDatasetVersions": {"MNQ|5m": f"recorded-{sha}"}, "sourceManifestHashes": {"MNQ|5m": sha}},
        "sessions": sessions, "coverage": [accumulator.finalize()],
    }, labels


async def run(args):
    output, variant = args.output, args.variant
    output.mkdir(parents=True)
    fixture = output / "fixture"
    fixture.mkdir()
    origin = datetime(2026, 1, 5, 15, 30, tzinfo=UTC)
    prices = [100.0 + 0.25 * index for index in range(25)] + [99.0, 109.0, 165.0]
    if variant == "open":
        prices.pop()
    times = [int(origin.timestamp()) + index * 300 for index in range(len(prices))]
    end = datetime.fromtimestamp(times[-1] + 300, UTC)
    score_start = datetime.fromtimestamp(times[-2], UTC)
    request_end = datetime.fromtimestamp(times[-1], UTC)
    certified_end = None
    if variant in {"certified", "closed"}:
        origin, end = certified_schedule(variant)
        certified_end = end
        _, labels = certified_coverage(origin, end, "0" * 64)
        pattern = prices
        hours = ZoneInfo("America/Chicago")
        times = [int(label.timestamp()) for label in labels]
        prices = []
        for label in labels:
            local = label.astimezone(hours)
            offset = (local.hour * 60 + local.minute - 570) // 5
            prices.append(pattern[offset] if 0 <= offset < len(pattern) else 100.0)
        score_start = origin
        request_end = end
        if variant == "closed":
            score_start = datetime(2019, 5, 11, tzinfo=UTC)
            end = datetime(2019, 5, 12, 12, tzinfo=UTC)
            request_end = end
    elif variant == "exhausted":
        score_start = origin
        prices[-2] = 6000.0
    table = pa.table({
        "time": times,
        "nyCloseSecond": [
            sum(value * weight for value, weight in zip(
                datetime.fromtimestamp(time + 300, ZoneInfo("America/New_York")).timetuple()[3:6],
                (3600, 60, 1),
            )) for time in times
        ],
        "open": prices, "high": [price + 10 for price in prices],
        "low": [price - 10 for price in prices], "close": prices, "volume": [100.0] * len(prices),
    })
    with (fixture / "5m.arrow").open("wb") as file, pa.ipc.new_stream(file, table.schema) as writer:
        writer.write_table(table)
    sha = hashlib.sha256((fixture / "5m.arrow").read_bytes()).hexdigest()
    manifest = {"scoreStart": times[0], "coverageStart": times[0], "sources": {"5m": {"sha256": sha, "start": times[0]}}}
    (fixture / "manifest.json").write_text(json.dumps(manifest))
    workflow = json.loads((SDK / "tests/fixtures/prepared_qqq_workflow.json").read_text().replace("QQQ", "MNQ"))
    contract = SourceExecutionContract(sourceHash=SOURCE_HASH, sourceCodeHash=SOURCE_CODE_HASH, instrumentId="future.MNQ")
    workflow["metadata"] = {**(workflow["metadata"] or {}), "sourceExecutionContract": contract.model_dump(mode="json"),
                            "sourceExecutionContractHash": contract.contract_hash}
    workflow["runtimeSpecs"] = {
        "riskSpec": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
        "eeSpec": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": [build_source_execution_ee_rule(contract)]},
    }
    binding = SourceExecutionHistoryBinding(historyOrigin=origin, historySourceVersionId=f"recorded-{sha}",
                                            sourceManifestHash=sha, contractHash=contract.contract_hash)
    async with Redis(unix_socket_path=str(args.redis_socket)) as redis:
        market = PreparedData(redis, columnar=True)
        locator = studio.decode_reference_locator(await studio.seed(
            redis, fixture, manifest, times[-1] + 300, frames=["5m"], explicit_closure=True))
        locator["sourceCoverageStartTimes"] = {"MNQ|5m": origin.isoformat()}
        locator = studio.encode_reference_locator(locator)
        bars = read_bars(fixture, "MNQ", "5m")
        kind = args.kind
        packet = packet_for(fixture, workflow, bars, kind)
        packet["request"]["endTime"] = request_end.isoformat()
        packet["request"]["dataSource"] = {"type": "market_data_service", "requireCompleteCoverage": False}
        packet["request"]["execution"].update(initialCash=10000, flattenAtEnd=False, feeProfileId=None,
            commissionPerContract=.5, commissionModel="cash_per_contract",
            fillModel={"type": "bar_close"} if kind == "backtest" else "bar_close",
            slippageModel={"type":"fixed_ticks", "ticks": 0, "tickSize":.25},
            sourceExecutionContract=contract.model_dump(mode="json"), sourceExecutionHistoryBinding=binding.model_dump(mode="json"))
        if variant not in {"plain", "open"}:
            calendar = None
            calendar_hash = None
            fee_hash = None
            if variant == "fee":
                override = freeze_source_fee_override(contract, "fee_profile.ibkr_default.v2")
                packet["request"]["execution"].update(
                    sourceExecutionFeeOverride=override.model_dump(mode="json"),
                    feeProfileId=override.feeProfileId, commissionPerContract=None,
                )
                fee_hash = override.override_hash
            if variant == "observed":
                calendar = {
                    "schemaVersion": "source-score-calendar.v2", "coverageBasis": "OBSERVED_TIMESTAMPS",
                    "observationStatus": "DEFERRED_TO_REPLAY", "datasetKey": "MNQ|5m", "timezone": "America/New_York",
                    "window": {"startTime": origin.isoformat(),
                               "endTime": end.isoformat()},
                }
            if certified_end is not None:
                calendar, _ = certified_coverage(origin, certified_end, sha)
            if calendar is not None:
                packet["request"]["execution"]["sourceScoreCalendar"] = calendar
                calendar_hash = canonical_hash(calendar)
            score = SourceScoringContract(historyBindingHash=binding.binding_hash, sourceCalendarHash=calendar_hash,
                sourceFeeOverrideHash=fee_hash,
                frozenAuthorizationHash="b" * 64, authorizedReadStart=origin,
                authorizedReadEndExclusive=certified_end or end,
                historyOrigin=origin, scoreStart=score_start, scoreEndExclusive=end)
            packet["request"]["execution"]["sourceScoringContract"] = score.model_dump(mode="json")
        if variant == "selected":
            from strategy_studio_service.source_prefix_selection_policy import Selection

            selection = Selection(selectionId="local-selection", stage="R03", start=score_start, endExclusive=end)
            packet["request"]["execution"]["sourceSelectionBinding"] = {
                "schemaVersion": "source-selection-binding.v1", "policyHash": "e" * 64,
                "selectionHash": canonical_hash(selection.model_dump(mode="json")),
                "selectionId": selection.selectionId, "stage": selection.stage,
            }
        analysis = "monteCarlo" if kind == "backtest" else "monteCarloStress"
        packet["request"]["postRunAnalyses"] = {analysis: {"enabled": False}}
        service = studio.FrozenStudioContext(workflow)
        traces = []
        private_reports = []
        original = NativeExecutionTrace.emit

        def remember(trace, kind, **facts):
            if not traces or traces[-1] is not trace:
                traces.append(trace)
            original(trace, kind, **facts)

        def capture_selection(report):
            private_reports.append(report.model_dump(mode="json", by_alias=True))
            return disclose(report)

        with ExitStack() as capture:
            capture.enter_context(patch.object(NativeExecutionTrace, "emit", remember))
            if variant == "selected":
                from strategy_studio_service import backtest_runner
                from strategy_studio_service.source_selection_disclosure import selected_public_report as disclose

                capture.enter_context(patch.object(backtest_runner, "selected_public_report", capture_selection))
            python, _ = await execute(args, "python", kind, service, market, packet, locator)
            if args.python_only:
                print(python["execution"].get("sourceScoreAccounting", {}).get("termination"), flush=True)
                return
            market.sources.clear()
            market.batch_sizes.clear()
            rust, _ = await execute(args, "rust", kind, service, market, packet, locator)
        if variant == "selected":
            from strategy_studio_service.source_selection_disclosure import validate_public_report

            validate_public_report(python)
            validate_public_report(rust)
            if difference := first_diff(
                {key: value for key, value in python.items() if key != "generatedAt"},
                {key: value for key, value in rust.items() if key != "generatedAt"},
            ):
                raise ValueError(f"Disclosed selection differs at {difference}")
            python, rust = private_reports
            python.setdefault("engineeringPerformance", None)
        native_case = output / packet["runId"]
        if "executionTrace" not in python:
            assert "executionTrace" not in rust and len(traces) == 1
            captured = traces[0].snapshot()
            (output / "python-execution-trace.json").write_text(json.dumps(captured))
            python["executionTrace"] = captured
            rust["executionTrace"] = json.loads((native_case / "execution-trace.json").read_text())
        proof = compare(python, rust, json.loads((native_case / "trades.json").read_text())) | transport_receipt(market, [("MNQ", "5m")])
        proof["scoredBars"] = rust["signals"]["evaluatedBars"]
        if variant == "selected":
            proof["completeSelectionDisclosure"] = True
        (output / f"{kind}-parity.json").write_text(json.dumps(proof, indent=2))
        print(proof, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rust_bin", type=Path)
    parser.add_argument("redis_socket", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--variant", default="plain", choices=("plain", "open", "scored", "observed", "certified", "closed", "exhausted", "selected", "fee"))
    parser.add_argument("--kind", default="backtest", choices=("backtest", "simulation"))
    parser.add_argument("--python-only", action="store_true")
    parser.set_defaults(report_only=False)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
