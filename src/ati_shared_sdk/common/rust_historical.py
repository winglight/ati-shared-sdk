"""Bounded subprocess transport for the Rust Studio historical executor."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from struct import Struct
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.market_data.historical_bar_columns import HistoricalBarColumns

HISTORICAL_PLAN_VERSION = "ati-studio-historical-plan.v2"
PREPARED_PORTFOLIO_PLAN_VERSION = "ati-prepared-shared-account.v1"

_FRAMES = (("15m", 900), ("5m", 300), ("1m", 60))
_LENGTH = Struct("<I")
_BAR = Struct("<qi5dB")
_DAILY_FIELDS = Struct("<qqq32s")
_MAX_BATCH = 8192
# Long multi-timeframe research can carry a publication receipt per context bar.
_MAX_PLAN_BYTES = 16 * 1024 * 1024
_MAX_CHART_FIELDS_BYTES = 32_768
_CHART_BASE_FIELDS = frozenset(("timestamp", "time", "symbol", "timeframe", "open", "high", "low", "close", "volume"))
_ZONE = ZoneInfo("America/New_York")
_Report = TypeVar("_Report")


@dataclass(frozen=True)
class PreparedArrowReplay:
    sources: list[dict[str, Any]]
    payloads: Callable[[], AsyncIterator[bytes]]
    renew: Callable[[], Awaitable[None]]
    ttl_seconds: int
    redis_socket: Path | None = None


def _named_sources(header: bytes, prefix: bytes, primary: tuple[str, str]) -> list[tuple[str, str]]:
    received = json.loads(header[len(prefix):])
    if not isinstance(received, list) or not received or any(
        not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
        or _frame_width(item[1]) is None for item in received
    ):
        raise ValueError("RUST_STUDIO_UNEXPECTED_READY_RECEIPT")
    named = [tuple(item) for item in received]
    if len(set(named)) != len(named) or primary not in named:
        raise ValueError("RUST_STUDIO_UNEXPECTED_READY_RECEIPT")
    return named


def _frame_width(timeframe):
    if timeframe == "1d":
        return 86_400
    if not isinstance(timeframe, str) or not 2 <= len(timeframe) <= 6:
        return None
    count, unit = timeframe[:-1], timeframe[-1]
    if count.startswith("0") or not count.isascii() or not count.isdigit():
        return None
    width = int(count) * {"s": 1, "m": 60, "h": 3600}.get(unit, 0)
    return width if 0 < width < 86400 else None


def _owned_daily_clock(request, start, end):
    config = (request.get("execution") or {}).get("dailyExecutionClock")
    if config is None:
        return None
    symbols = request.get("symbols") or []
    if len(symbols) != 1 or request.get("timeframe") != "1d":
        raise ValueError("daily_clock_requires_single_daily_instrument")
    locator = request.get("marketDataSnapshotLocator")
    if not locator:
        return None
    from .historical_runtime.daily_clock import DailyReplayClock
    from .market_data.daily_clock_transport import manifest_owner
    from .market_data.references import _decode_locator

    receipt = manifest_owner(_decode_locator(locator), symbol=symbols[0], timeframe="1d",
                             start=start, end=end, owner_ref=config["ownerRef"])
    if receipt is None or receipt["sourceVersionId"] != config["sourceVersionId"]:
        raise ValueError("daily_clock_owner_receipt_mismatch")
    return DailyReplayClock(receipt)


def _observed_bar_day_binding(request, start, end):
    execution = request.get("execution") or {}
    context = request.get("workerContext") or {}
    if execution.get("researchObservedBarPolicy") is None and "__cloudStudyDataPolicy__" not in context:
        return None
    from types import SimpleNamespace
    from .market_data.observed_bar_sessions import policy_for_request, validate_prepared
    from .market_data.references import decode_reference_locator

    native = SimpleNamespace(execution=SimpleNamespace(**execution), worker_context=context,
                             market_data_source_bindings=request.get("marketDataSourceBindings"),
                             data_source=request.get("dataSource"), start_time=start, end_time=end)
    if policy_for_request(native) is None or not request.get("marketDataSnapshotLocator"):
        return None
    manifest = decode_reference_locator(request["marketDataSnapshotLocator"])
    validate_prepared(native, manifest)
    return manifest["observedBarDayPolicyHash"]


def _certified_source_calendar_hash(request):
    execution = request.get("execution") or {}
    calendar = execution.get("sourceScoreCalendar")
    if not isinstance(calendar, Mapping) or calendar.get("schemaVersion") != "source-score-calendar.v1":
        return None
    from .source_score_calendar import SourceScoreCalendar
    from .source_scoring import SourceScoringContract

    score = SourceScoringContract.model_validate(execution.get("sourceScoringContract"))
    source = SourceScoreCalendar(score, calendar, expected_calendar_hash=score.sourceCalendarHash,
                                 history_binding=execution.get("sourceExecutionHistoryBinding"))
    return source.hash


def _stress_timestamp(event):
    raw = event.get("eventTime")
    if isinstance(raw, str):
        try:
            raw = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(raw, datetime):
        return None
    return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)


async def run_simulation_stress(executable, analysis_id, input_set, config, *, generated_at=None,
                                report_context=None, on_cpu_seconds=None):
    """Pass frozen event evidence to the native simulation analysis kernel."""
    from .monte_carlo.inputs import stable_input_hash

    generated_at = generated_at or datetime.now(UTC)
    risk_rows = []
    for row in input_set.risk_events:
        clock = _stress_timestamp(row)
        risk_rows.append({"row": row, "newYorkDate": clock.astimezone(_ZONE).date().isoformat() if clock else None})
    payload = {
        "analysisId": analysis_id,
        "source": {"type": input_set.source_type, "runId": input_set.source_run_id,
                   "workflowId": input_set.workflow_id, "workflowVersion": input_set.workflow_version,
                   "inputHash": stable_input_hash(input_set)},
        "generatedAt": generated_at.isoformat(), "seed": config.seed,
        "iterationCount": config.iteration_count, "methods": config.methods,
        "constraints": config.constraints, "stress": config.stress,
        "orders": input_set.order_events,
        "risks": risk_rows,
        "signalDays": [(_stress_timestamp(row) or generated_at).date().isoformat() for row in input_set.signal_events],
        "diagnostics": input_set.simulation_report.get("signalDiagnostics"),
    }
    if report_context is not None:
        payload["reportContext"] = report_context
    return await _run_analysis(executable, "historical-studio-simulation-stress", payload,
                               on_cpu_seconds=on_cpu_seconds)


async def run_backtest_analysis(executable, analysis_id, input_set, config, *, backtest_report,
                                profile, profile_snapshot=None, generated_at=None,
                                batch_input=None, batch_id=None, on_cpu_seconds=None):
    """Build a Studio analysis from the frozen completed backtest inputs."""
    from .monte_carlo.inputs import stable_input_hash

    def trade_wire(trade):
        def utc_clock(value):
            return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value

        entry, exit_clock = utc_clock(trade.entry_time), utc_clock(trade.exit_time)
        clock = exit_clock or entry
        return {
            "quantity": trade.quantity, "pnl": trade.pnl,
            "entryTime": entry.isoformat() if entry else None,
            "exitTime": exit_clock.isoformat() if exit_clock else None,
            "newYorkDay": clock.astimezone(_ZONE).date().isoformat() if clock else None,
        }

    payload = {
        "analysisId": analysis_id,
        "source": {"type": input_set.source_type, "runId": input_set.source_run_id,
                   "workflowId": input_set.workflow_id, "workflowVersion": input_set.workflow_version,
                   "inputHash": stable_input_hash(input_set)},
        "generatedAt": (generated_at or datetime.now(UTC)).isoformat(),
        "seed": config.seed, "reportSeed": config.seed,
        "iterationCount": config.iteration_count, "methods": config.methods,
        "constraints": config.constraints, "stress": config.stress, "sizing": config.position_sizing,
        "initialCash": input_set.initial_cash, "currentQuantity": input_set.current_quantity,
        "commission": input_set.commission, "tickValue": input_set.tick_value,
        "trades": [trade_wire(trade) for trade in input_set.trades], "dailyPnl": input_set.daily_pnl,
        "backtestReport": backtest_report, "profile": profile, "profileSnapshot": profile_snapshot or None,
    }
    frozen_request = (backtest_report or {}).get("request") or {}
    if frozen_request.get("taskTemplateId") == "run_template.topstep_50k_combine":
        payload["equityCurve"] = input_set.equity_curve
    source_batch = input_set if input_set.source_type == "backtest_batch" else batch_input
    if source_batch is not None:
        payload.update(batchRuns=source_batch.batch_runs, batchMetadata=source_batch.metadata, batchId=batch_id)
    return await _run_analysis(executable, "historical-studio-backtest-analysis", payload,
                               on_cpu_seconds=on_cpu_seconds)


async def _run_analysis(executable, command, payload, *, on_cpu_seconds=None):
    from .monte_carlo.schemas import MonteCarloReport

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False, default=str).encode()
    process = await asyncio.create_subprocess_exec(
        str(executable), command, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stderr = b""
    interrupted = 0.0
    try:
        report, stderr = await process.communicate(encoded)
        if process.returncode != 0:
            raise _failure(b"\n".join(line for line in stderr.splitlines() if not line.startswith(b"CPU_SECONDS ")))
        return MonteCarloReport.model_validate_json(report)
    finally:
        if process.returncode is None:
            if on_cpu_seconds is not None:
                interrupted = _running_cpu_seconds(process.pid)
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        if on_cpu_seconds is not None:
            on_cpu_seconds(_reported_cpu_seconds(stderr, interrupted))


def _epoch(clock: datetime) -> int:
    if clock.utcoffset() is None or clock.microsecond:
        raise ValueError("RUST_STUDIO_CLOCK_INVALID")
    return int(clock.timestamp())


def _window_epoch(clock: datetime, *, lower_bound: bool) -> int:
    # Replay events use integral seconds. Project a closed interval without
    # admitting a whole-second event outside the original request.
    whole = _epoch(clock.replace(microsecond=0))
    return whole + int(lower_bound and clock.microsecond != 0)


@lru_cache(maxsize=4096)
def _ny_offset_at_hour(hour: int) -> int:
    # New York changes its offset on whole UTC hours over the supported history.
    local = datetime.fromtimestamp(hour * 3600, tz=_ZONE)
    return int(local.utcoffset().total_seconds())


def _encode_columns(batch: HistoricalBarColumns, width: int, flags: int = 0) -> bytes:
    import numpy as np

    fields = ("open", "high", "low", "close", "volume")
    packet = np.empty(len(batch), dtype=[("timestamp", "<i8"), ("clock", "<i4"),
                                        *((field, "<f8") for field in fields), ("flags", "u1")])
    times = batch.rows.column("timestamp").to_numpy(zero_copy_only=True)
    seconds = times.astype("datetime64[s]")
    if np.any(times != seconds):
        raise ValueError("RUST_STUDIO_CLOCK_INVALID")
    labels = seconds.view(np.int64)
    closes = labels + width
    hours, index = np.unique(closes // 3600, return_inverse=True)
    offsets = np.fromiter((_ny_offset_at_hour(int(hour)) for hour in hours), dtype=np.int32, count=len(hours))
    packet["timestamp"] = labels
    packet["clock"] = (closes + offsets[index]) % 86_400
    packet["flags"] = flags
    for field in fields:
        column = batch.rows.column(field)
        if column.null_count:
            raise ValueError("RUST_STUDIO_BAR_INVALID")
        packet[field] = column.to_numpy(zero_copy_only=True)
    return _LENGTH.pack(len(batch)) + packet.tobytes()


def _write_native_input(writer: asyncio.StreamWriter, payload: bytes | bytearray) -> None:
    try:
        writer.write(payload)
    except RuntimeError as error:
        # uvloop can discover a closed subprocess pipe before drain() runs.
        if not writer.is_closing():
            raise
        raise BrokenPipeError("Native replay input pipe is closed") from error


def _mnq_daily_boundary(row, label):
    from .market_data.source_constants import DAILY_AVAILABILITY_DERIVATION, DATABENTO_DAILY_POLICY
    from .market_data.read_semantics import MNQ_DAILY_SOURCE_SEMANTICS
    day = datetime.fromtimestamp(label, UTC).date()
    boundary = int(datetime.combine(day, time(17), ZoneInfo("America/Chicago")).timestamp())
    if (label % 86400 or row.get("isClosed") is not True
            or row.get("sourceContextSemantics") not in (None, MNQ_DAILY_SOURCE_SEMANTICS)
            or row.get("availabilityDerivation") != DAILY_AVAILABILITY_DERIVATION
            or row.get("sourceDailyPolicy") != DATABENTO_DAILY_POLICY
            or row.get("barTimeSemantics") != "trade_date_label"
            or row.get("aggregationBoundary") is None or _epoch(row["aggregationBoundary"]) != boundary
            or row.get("availableAt") is None or _epoch(row["availableAt"]) != boundary):
        raise ValueError("RUST_STUDIO_MNQ_DAILY_CONTEXT_UNVERIFIED")
    return boundary


async def _write_series(writer, bars, width, *, preserve_close_aliases, named_source=None, columnar_flag=0,
                        daily_clock=None, chart_start=None, protection_volume=False, prepared_trade_bars=False, mnq_daily=False):
    from ati_shared_sdk.common.market_data.read_semantics import DATABENTO_TRADE_BARS_FIELD, DATABENTO_TRADE_BARS_VERSION
    previous_hour = None
    offset = 0
    previous_daily = None
    item_size = _BAR.size + (_DAILY_FIELDS.size if daily_clock is not None else 0)
    async with aclosing(bars) as batches:
        async for batch in batches:
            if not 0 < len(batch) <= _MAX_BATCH:
                raise ValueError("RUST_STUDIO_BATCH_SIZE_INVALID")
            if isinstance(batch, HistoricalBarColumns):
                if daily_clock is not None or mnq_daily:
                    raise ValueError("daily_clock_receipt_columns_required")
                _write_native_input(writer, _encode_columns(batch, width, columnar_flag))
                await writer.drain()
                continue
            packet = bytearray(_LENGTH.size + len(batch) * item_size)
            evidence_rows = bytearray()
            _LENGTH.pack_into(packet, 0, len(batch))
            for index, row in enumerate(batch):
                if named_source is not None:
                    symbol, timeframe = named_source
                    if row.get("symbol", symbol) != symbol or row.get("timeframe", timeframe) != timeframe:
                        raise ValueError("RUST_PORTFOLIO_SOURCE_IDENTITY_MISMATCH")
                label = _epoch(row["timestamp"])
                close_epoch = _mnq_daily_boundary(row, label) if mnq_daily else label + width
                start = _LENGTH.size + index * item_size
                if daily_clock is None:
                    for field in ("end", "availableAt", "available_at", "revisionAvailableAt", "revision_available_at"):
                        if row.get(field) is not None and _epoch(row[field]) != close_epoch:
                            raise ValueError("RUST_STUDIO_BAR_CLOCK_UNSUPPORTED")
                else:
                    view, previous_daily = daily_clock.view(row, previous_daily)
                    evidence = view["_dailyClock"]
                    expected = _epoch(evidence["expected"]) if evidence["expected"] is not None else 0
                    _DAILY_FIELDS.pack_into(packet, start + _BAR.size, _epoch(view["timestamp"]), _epoch(view["end"]),
                                           expected, bytes.fromhex(evidence["proofHash"]))
                    proof = json.dumps({key: view[key] for key in ("dailyClockProof", "dailyClockReceipt")},
                                       separators=(",", ":"), allow_nan=False).encode()
                    if len(proof) > 32_768:
                        raise ValueError("daily_clock_report_receipt_too_large")
                    evidence_rows.extend(_LENGTH.pack(len(proof)))
                    evidence_rows.extend(proof)
                if row.get("closed") is False or row.get("is_closed") is False or row.get("isClosed") is False:
                    raise ValueError("RUST_STUDIO_UNCLOSED_BAR")
                hour = close_epoch // 3600
                if hour != previous_hour:
                    offset = _ny_offset_at_hour(hour)
                    previous_hour = hour
                seconds = (close_epoch + offset) % 86_400
                flags = int(row.get("end") is not None) | (2 * int(row.get("isClosed") is True))
                if preserve_close_aliases:
                    flags |= (4 * int(row.get("is_closed") is True)) | (8 * int(row.get("closed") is True))
                if mnq_daily:
                    flags |= 16  # verified MNQ daily context, decoded only for this named series
                if prepared_trade_bars and width in (60, 300) and row.get(DATABENTO_TRADE_BARS_FIELD) == DATABENTO_TRADE_BARS_VERSION:
                    flags |= 128
                extras = None
                if chart_start is not None and label >= chart_start:
                    extras = {key: value for key, value in row.items() if key not in _CHART_BASE_FIELDS}
                elif protection_volume and row.get("averageVolume") is not None:
                    extras = {"averageVolume": row["averageVolume"]}
                if extras:
                    from pydantic_core import to_json

                    additional_fields = to_json(extras)
                    if len(additional_fields) > _MAX_CHART_FIELDS_BYTES:
                        raise ValueError("RUST_STUDIO_CHART_FIELDS_TOO_LARGE")
                    flags |= 64
                    evidence_rows.extend(_LENGTH.pack(len(additional_fields)))
                    evidence_rows.extend(additional_fields)
                _BAR.pack_into(
                    packet, start, label, seconds,
                    row["open"], row["high"], row["low"], row["close"], row["volume"], flags,
                )
            _write_native_input(writer, packet)
            if evidence_rows:
                # Optional row evidence follows the fixed-width batch.
                _write_native_input(writer, evidence_rows)
            await writer.drain()
    _write_native_input(writer, _LENGTH.pack(0))
    await writer.drain()


def _pack_plan(payload: Any) -> bytes:
    plan = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(plan) > _MAX_PLAN_BYTES:
        raise ValueError("RUST_STUDIO_PLAN_SIZE_INVALID")
    return _LENGTH.pack(len(plan)) + plan


def _fixed_risk_calendar(kind, request, workflow, effective_risk_spec, start, end):
    from .session_risk import no_overnight_rule_params

    if kind == "backtest" and request.get("risk", {}).get("enabled") is False:
        return None
    raw = effective_risk_spec
    if raw is None:
        raw = workflow.get("runtimeSpecs", {}).get("riskSpec")
    overnight = no_overnight_rule_params(raw)
    policy = (overnight or {}).get("fixedSession")
    if policy is None:
        return None
    zone = ZoneInfo(policy["timezone"])
    opens, closes = (time.fromisoformat(policy[key]) for key in ("open", "close"))
    weekdays = set(policy["weekdays"])
    day, last = start.astimezone(zone).date(), end.astimezone(zone).date()
    rows = []
    while day <= last:
        if day.weekday() in weekdays:
            opened, closed = (int(datetime.combine(day, clock, zone).timestamp()) for clock in (opens, closes))
            if opened < closed:
                rows.append([opened, closed])
        if day == last:
            break
        day += timedelta(days=1)
    return {"policy": policy, "rows": rows}


def _freeze_entry_day_calendars(request, start, end):
    execution = request.get("execution", {})
    daily = execution.get("strategyEntryCountLimit")
    session = execution.get("strategySessionEntryLimit")
    if daily is None and session is None:
        return None
    if session is not None:
        from pydantic import TypeAdapter

        from .source_session_entry_budget import SourceSessionEntryBudget, StrategySessionEntryPolicy

        policy = TypeAdapter(StrategySessionEntryPolicy).validate_python(session)
        policy.require_window(request["symbols"], start, end)
        # Match the reference replay's validation of the complete retained calendar.
        SourceSessionEntryBudget(policy)
    schedule = execution.get("strategyNextOpenSchedule") or {}
    if schedule.get("schemaVersion") == "strategy-next-open-schedule.v1":
        end = max(end, datetime.fromisoformat(schedule["endTime"].replace("Z", "+00:00")))

    def grouping(zone_name, reset):
        zone = ZoneInfo(zone_name)
        day = start.astimezone(zone).date() - timedelta(days=1)
        last = end.astimezone(zone).date() + timedelta(days=2)
        if (last - day).days > 20_000:
            raise ValueError("source entry day grouping exceeds native range")
        bounds = {}
        while day <= last:
            boundary = datetime.combine(day, reset, zone)
            observed_date = boundary.astimezone(UTC).astimezone(zone).date()
            bounds[int(boundary.timestamp())] = (observed_date - datetime(1970, 1, 1).date()).days
            day += timedelta(days=1)
        return {"timezone": zone_name, "bounds": sorted(bounds.items())}

    return {
        "daily": grouping(daily["timezone"], time.min) if daily else None,
        "session": grouping("America/Chicago", time(17)) if session and
        session["schemaVersion"] == "strategy-session-entry-limit.v2" else None,
    }


def _freeze_market_close_clocks(effective_risk_spec, request, start, end):
    if not effective_risk_spec or effective_risk_spec.get("enabled") is False:
        return None
    groups = effective_risk_spec.get("rules", {})
    rows = [rule for scope in ("preEntry", "position") for rule in groups.get(scope, [])
            if rule.get("enabled") is not False and rule.get("type") == "market_close_protection"]
    if not rows:
        return None
    from .risk_runtime import market_close_protection_params, market_close_protection_state, parse_local_time

    symbol = request["symbols"][0]
    rules = {}
    for row in rows:
        params = row.get("params") or {}
        canonical = market_close_protection_state(start, params, symbol=symbol)
        if not canonical.get("evaluated"):
            raise ValueError(canonical["reason"])
        metrics = canonical["metrics"]
        effective = market_close_protection_params(params, symbol=symbol)
        close = parse_local_time(effective.get("marketCloseTime") or effective.get("closeTime"))
        reopen = parse_local_time(effective.get("marketReopenTime") or effective.get("reopenTime"))
        zone = ZoneInfo(metrics["timezone"])
        entry_lead = timedelta(minutes=max(metrics["noEntryBeforeCloseMinutes"], 0))
        force_lead = timedelta(minutes=max(metrics["forceCloseBeforeCloseMinutes"], 0))
        first_day = start.astimezone(zone).date() - max(entry_lead, force_lead) - timedelta(days=2)
        last_day = end.astimezone(zone).date() + timedelta(days=3)
        if (last_day - first_day).days > 20_000:
            raise ValueError("market close protection exceeds native calendar range")

        def seconds(clock):
            return clock.hour * 3600 + clock.minute * 60 + clock.second

        def microseconds(delta):
            return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds

        def offset_at(epoch):
            return int(datetime.fromtimestamp(epoch, UTC).astimezone(zone).utcoffset().total_seconds())

        offsets = []
        day = first_day
        while day <= last_day:
            midnight = int(datetime.combine(day, time.min, zone).timestamp())
            next_midnight = int(datetime.combine(day + timedelta(days=1), time.min, zone).timestamp())
            offset = offset_at(midnight)
            if not offsets or offsets[-1][1] != offset:
                offsets.append((midnight, offset))
            last_offset = offset_at(next_midnight - 1)
            if next_midnight > midnight and offset != last_offset:
                lower, upper = midnight, next_midnight - 1
                while lower + 1 < upper:
                    middle = (lower + upper) // 2
                    if offset_at(middle) == offset:
                        lower = middle
                    else:
                        upper = middle
                offsets.append((upper, last_offset))
            day += timedelta(days=1)
        fields = ("timezone", "symbol", "marketCloseTime", "marketReopenTime", "noEntryBeforeCloseMinutes",
                  "forceCloseBeforeCloseMinutes", "forceClosePosition")
        rules[row["ruleId"]] = {key: metrics[key] for key in fields} | {
            "offsets": offsets, "closeSecond": seconds(close), "reopenSecond": None if reopen is None else seconds(reopen),
            "entryLead": microseconds(entry_lead), "forceLead": microseconds(force_lead),
        }
    return rules


def _freeze_cash_session_closes(request, start, end):
    if (request.get("execution") or {}).get("cashSessionHold") != "next_cash_close_next_open.v1":
        return None
    from .strategy_semantics.indicator_kernels.cash_session import _schedule

    closes = sorted({int(closed.timestamp()) for year in range(start.year, end.year + 2)
                     for _, closed, _ in _schedule(year).values() if start <= closed})
    boundary = next((index for index, value in enumerate(closes) if value > end.timestamp()), len(closes))
    return closes[:boundary + 2]


def _freeze_cash_feature_calendar(workflow, request, start, end):
    cash = {"us_cash_session_ohlc", "us_cash_prior_session_poc"}
    if not any(
        computation.get("implementation", {}).get("name") in cash
        for node in workflow.get("nodes", [])
        if node.get("type") == "feature.indicator_pack" and node.get("enabled") is not False
        for computation in ((node.get("config") or {}).get("computations") or [])
    ):
        return None
    from .strategy_semantics.indicator_kernels.cash_session import _schedule

    if locator := request.get("marketDataSnapshotLocator"):
        from .market_data.references import _coverage_timestamp, _decode_locator

        dates = (_decode_locator(locator).get("datasetStartTimes") or {}).values()
        start = min([start, *(_coverage_timestamp(date) for date in dates)])
    # Include the calendar before the first retained bar for the prior-session POC.
    return sorted(
        (int(opened.timestamp()), int(closed.timestamp()))
        for year in range(max(start.year - 1, 1), end.year + 1)
        for opened, closed, _ in _schedule(year).values()
    )


def _encode_plan(
    *, kind: str, run_id: str, workflow: Mapping[str, Any], request: Mapping[str, Any],
    start: datetime, end: datetime, request_identity: Mapping[str, Any] | None = None,
    report_only: bool = False, chart: Mapping[str, Any] | None = None,
    backtest_metadata: Mapping[str, Any] | None = None,
    execution_start: datetime | None = None,
    inline_stress: Mapping[str, Any] | None = None,
    simulation_order_reference: Mapping[str, Any] | None = None,
    simulation_execution_calibration: Mapping[str, Any] | None = None,
    candidate_workflow_hash: str | None = None,
    candidate_source_identity: Mapping[str, Any] | None = None,
    inline_backtest_analysis: Mapping[str, Any] | None = None,
    effective_risk_spec: Mapping[str, Any] | None = None,
    account_configuration: Mapping[str, Any] | None = None,
    daily_clock=None,
    source_history_receipt: Mapping[str, Any] | None = None,
    uploaded_bars: bytes | None = None,
    admission: bool = False,
) -> bytes:
    data_source = request.get("dataSource") or {}
    execution = request.get("execution") or {}
    prepared_coverage = not admission and execution.get("researchBarCoveragePolicy") is not None
    if "researchDataWindow" in execution or prepared_coverage:
        from types import SimpleNamespace

        from .market_data.preparation import (
            validate_request_research_bar_coverage,
            validate_request_research_data_window,
        )

        scoped = SimpleNamespace(execution=SimpleNamespace(**execution), start_time=start, end_time=end,
                                 timeframe=request.get("timeframe"),
                                 market_data_snapshot_locator=request.get("marketDataSnapshotLocator"))
        if "researchDataWindow" in execution:
            validate_request_research_data_window(scoped)
        if prepared_coverage:
            if not scoped.market_data_snapshot_locator:
                raise ValueError("research source bar coverage requires valid prepared references")
            symbols = request.get("symbols") or ()
            datasets = [(symbols[0], scoped.timeframe)] if symbols else None
            validate_request_research_bar_coverage(scoped, datasets=datasets)
    if data_source.get("type") == "uploaded_dataset":
        request = {**request, "dataSource": {**data_source, "bars": []}}
    payload = {
        "schemaVersion": HISTORICAL_PLAN_VERSION,
        "kind": kind,
        "runId": run_id,
        "workflow": workflow,
        "request": request,
        "start": _window_epoch(start, lower_bound=True),
        "end": _window_epoch(end, lower_bound=False),
        "requestIdentity": request_identity,
        "reportOnly": report_only,
        "chart": chart,
        "backtestMetadata": backtest_metadata,
    }
    if uploaded_bars is not None:
        payload["uploadedBarsReceipt"] = {
            "bytes": len(uploaded_bars), "sha256": hashlib.sha256(uploaded_bars).hexdigest(),
        }
    if execution_start is not None and execution_start != start:
        payload["executionStart"] = _window_epoch(execution_start, lower_bound=True)
    if daily_clock is not None:
        payload["dailyClockOwner"] = {key: daily_clock.receipt[key]
                                      for key in ("dailyClockOwnerRef", "sourceVersionId", "ownerHash")}
    if observed_binding := _observed_bar_day_binding(request, start, end):
        payload["observedBarDayPolicyHash"] = observed_binding
    if source_history_receipt is not None:
        payload["sourceExecutionReceipt"] = source_history_receipt
    if calendar_hash := _certified_source_calendar_hash(request):
        payload["certifiedSourceCalendarHash"] = calendar_hash
    if inline_stress is not None:
        payload["inlineStress"] = inline_stress
    if simulation_order_reference is not None:
        payload["simulationOrderReference"] = simulation_order_reference
    if simulation_execution_calibration is not None:
        payload["simulationExecutionCalibration"] = simulation_execution_calibration
    if candidate_workflow_hash is not None:
        payload["candidateWorkflowHash"] = candidate_workflow_hash
    if candidate_source_identity is not None:
        payload["candidateSourceIdentity"] = candidate_source_identity
    if inline_backtest_analysis is not None:
        payload["inlineBacktestAnalysis"] = inline_backtest_analysis
    if fixed := _fixed_risk_calendar(kind, request, workflow, effective_risk_spec, start, end):
        payload["fixedRiskCalendar"] = fixed
    if entry_calendars := _freeze_entry_day_calendars(request, start, end):
        payload["entryDayCalendars"] = entry_calendars
    if cash_closes := _freeze_cash_session_closes(request, start, end):
        payload["cashSessionCloses"] = cash_closes
    if cash_calendar := _freeze_cash_feature_calendar(workflow, request, start, end):
        payload["cashFeatureCalendar"] = cash_calendar
    timeframe = request.get("timeframe")
    instrument = _freeze_instrument_execution(kind, request, workflow)
    if instrument is not None:
        payload["instrument"] = instrument
    if account_configuration is not None:
        payload["accountConfiguration"] = account_configuration
    if effective_risk_spec is not None:
        payload["riskSpec"] = effective_risk_spec
    elif _frame_width(timeframe) is not None and (
        kind == "simulation" or (request.get("risk") or {}).get("enabled") is True
    ):
        from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk

        payload["riskSpec"] = compile_strategy_v3_risk((workflow.get("runtimeSpecs") or {}).get("riskSpec") or {})
    if market_close := _freeze_market_close_clocks(payload.get("riskSpec"), request, start, end):
        payload["marketCloseClocks"] = market_close
    if coded_features := _freeze_coded_indicator_metadata(workflow):
        payload["codedIndicatorMetadata"] = coded_features
    return _pack_plan(payload)


def _freeze_coded_indicator_metadata(workflow: Mapping[str, Any]) -> dict[str, Any] | None:
    nodes = {
        node["nodeId"]: node for node in workflow.get("nodes") or ()
        if isinstance(node, Mapping) and isinstance(node.get("nodeId"), str) and node.get("enabled", True)
    }
    coded_nodes = {node_id for node_id, node in nodes.items() if node.get("type") == "decision.coded_signal"}
    if not coded_nodes:
        return None
    features = [
        nodes.get(edge.get("fromNodeId"), {})
        for edge in workflow.get("edges") or ()
        if isinstance(edge, Mapping) and edge.get("toNodeId") in coded_nodes and edge.get("toInputKey") == "features"
    ]
    if len(features) != 1 or features[0].get("type") != "feature.indicator_pack":
        return None
    from .workflow_runtime.computation_replay import computation_replay_context_rows
    from .workflow_runtime.computation_runtime_cache import compile_runtime_computation_plan

    feature = features[0]
    config = feature["config"]
    plan = compile_runtime_computation_plan(config)
    return {
        "nodeId": feature["nodeId"],
        "indicatorConfig": config,
        "replayRetainedRows": computation_replay_context_rows(plan),
        "computationPlan": {
            "sourceVersion": plan.source_version,
            "requiredHistory": plan.required_history.as_dict(),
            "fingerprint": plan.fingerprint,
            "catalogFingerprint": plan.catalog_fingerprint,
            "implementations": [f"{item.implementation_name}@{item.implementation_version}" for item in plan.computations],
        },
    }


def _freeze_instrument_execution(
    kind: str, request: Mapping[str, Any], workflow: Mapping[str, Any],
) -> dict[str, Any] | None:
    from .execution_templates import FeeFill, calculate_fill_fees, resolve_fee_profile
    from .pricing_defaults import resolve_index_future_point_value, resolve_min_price_increment

    symbols = request.get("symbols")
    if not isinstance(symbols, (list, tuple)) or not symbols:
        return None
    symbol = symbols[0]
    execution = request.get("execution") or {}
    declared_crypto = (workflow.get("metadata") or {}).get("cryptoMarket")
    if execution.get("cryptoMarket") is not None or declared_crypto is not None:
        from .schemas.crypto_market import CryptoMarketContract

        crypto = CryptoMarketContract.model_validate(execution.get("cryptoMarket"))
        if declared_crypto is not None and CryptoMarketContract.model_validate(declared_crypto) != crypto:
            raise ValueError("RUST_STUDIO_CRYPTO_MARKET_BINDING_MISMATCH")
        return {
            "symbol": symbol, "assetClass": crypto.instrument.asset_class,
            "pointValue": float(crypto.instrument.contract_multiplier),
            "tickSize": float(crypto.instrument.tick_size), "feePerFill": 0.0,
        }
    # The recorded MNQ contract keeps its legacy economics for archived plans.
    if symbol == "MNQ":
        return None
    point = resolve_index_future_point_value(symbol)
    tick = resolve_min_price_increment(symbol, sec_type="FUT")
    if point is None or tick is None:
        from .symbols import normalize_symbol_token

        universe = workflow.get("universeSpec") or {}
        stocks = request.get("taskTemplateId") == "run_template.alpaca_us_equity_paper" or universe.get("instrumentType") == "STK"
        ticker = normalize_symbol_token(symbol)
        if (not stocks or ticker != symbol or not ticker or not ticker[0].isalpha()
                or not all(character.isascii() and (character.isalpha() or character in ".-") for character in ticker)):
            return None
        return {"symbol":symbol,"assetClass":"STK","pointValue":1.0,
                "tickSize":resolve_min_price_increment(symbol, sec_type="STK"),"feePerFill":0.0}
    sizing = execution.get("researchQuantity") or {}
    quantity = sizing.get("fixed") if sizing.get("mode") == "FIXED" else execution.get("defaultQuantity")
    if not isinstance(quantity, (int, float)) or isinstance(quantity, bool) or not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("RUST_STUDIO_FUTURES_QUANTITY_INVALID")
    override = execution.get("commissionPerContract")
    profile_id = execution.get("feeProfileId")
    if override is not None:
        if not isinstance(override, (int, float)) or not math.isfinite(override):
            raise ValueError("RUST_STUDIO_COMMISSION_INVALID")
        unit_fee = max(override, 0)
        fee = quantity * unit_fee
    elif profile_id:
        profile = resolve_fee_profile(profile_id)
        components = [component for component in profile.components if not component.asset_classes or "FUT" in component.asset_classes]
        if any(component.type not in {"product_round_turn", "per_contract_per_side", "monthly_fixed_cost", "profit_split"}
               for component in components):
            raise ValueError("RUST_STUDIO_FEE_PROFILE_UNSUPPORTED")
        fee = float(calculate_fill_fees(
            profile, FeeFill(product=symbol, assetClass="FUT", side="buy", quantity=quantity, price=1)).total)
        unit_fee = float(calculate_fill_fees(
            profile, FeeFill(product=symbol, assetClass="FUT", side="buy", quantity=1, price=1)).total)
    else:
        model = str(execution.get("commissionModel") or "none").strip().lower()
        if kind == "simulation" and model in {"ibkr_default", "ibkr", "interactive_brokers"}:
            legacy_product = "".join(character for character in symbol.upper() if character.isalpha())
            unit_fee = 0.62 if legacy_product in {"MES", "MNQ", "MYM", "M2K"} else 0.85
        else:
            from types import SimpleNamespace
            from .historical_runtime.economics import HistoricalEconomicsMixin

            _, unit_fee = HistoricalEconomicsMixin._commission_rate(
                SimpleNamespace(commission_per_contract=None, commission_model=model), symbol)
        fee = quantity * unit_fee
    return {"symbol": symbol, "pointValue": point, "tickSize": tick, "feePerFill": fee, "feePerContract": unit_fee}


async def check_historical_studio(
    executable: Path, *, kind: str, workflow: Mapping[str, Any],
    request: Mapping[str, Any], start: datetime, end: datetime, execution_start: datetime | None = None,
    effective_risk_spec: Mapping[str, Any] | None = None,
    account_configuration: Mapping[str, Any] | None = None,
    source_history_receipt: Mapping[str, Any] | None = None,
    candidate_workflow_hash: str | None = None,
    candidate_source_identity: Mapping[str, Any] | None = None,
) -> None:
    """Check task compatibility before queueing or preparing raw bars."""
    plan = _encode_plan(kind=kind, run_id="admission", workflow=workflow, request=request,
                        start=start, end=end, execution_start=execution_start,
                        effective_risk_spec=effective_risk_spec, account_configuration=account_configuration,
                        daily_clock=_owned_daily_clock(request,start,end), source_history_receipt=source_history_receipt,
                        candidate_workflow_hash=candidate_workflow_hash, candidate_source_identity=candidate_source_identity,
                        admission=True)
    process = await asyncio.create_subprocess_exec(
        str(executable), "historical-studio-check", stdin=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(5):
            _, stderr = await process.communicate(plan)
        if process.returncode != 0:
            raise _failure(stderr)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def run_historical_studio(
    executable: Path,
    output: Path,
    *,
    kind: str,
    run_id: str,
    workflow: Mapping[str, Any],
    request: Mapping[str, Any],
    start: datetime,
    end: datetime,
    read_batches: Callable[[str], AsyncIterator[list[dict[str, Any]] | HistoricalBarColumns]],
    read_named_batches: Callable[[str, str], AsyncIterator[list[dict[str, Any]] | HistoricalBarColumns]] | None = None,
    request_identity: Mapping[str, Any] | None = None,
    report_only: bool = False,
    chart: Mapping[str, Any] | None = None,
    backtest_metadata: Mapping[str, Any] | None = None,
    execution_start: datetime | None = None,
    inline_stress: Mapping[str, Any] | None = None,
    simulation_order_reference: Mapping[str, Any] | None = None,
    simulation_execution_calibration: Mapping[str, Any] | None = None,
    inline_backtest_analysis: Mapping[str, Any] | None = None,
    on_backtest_analysis: Callable[[dict[str, Any]], None] | None = None,
    effective_risk_spec: Mapping[str, Any] | None = None,
    account_configuration: Mapping[str, Any] | None = None,
    source_history_receipt: Mapping[str, Any] | None = None,
    on_cpu_seconds: Callable[[float], None] | None = None,
    report_decoder: Callable[[bytes], _Report] | None = None,
    candidate_workflow_hash: str | None = None,
    candidate_source_identity: Mapping[str, Any] | None = None,
    prepare_arrow: Callable[[list[tuple[str, str]]], PreparedArrowReplay | None] | None = None,
) -> dict[str, Any] | _Report:
    """Submit one prepared task and read the native report after successful exit.

    The caller owns source binding and output storage. Each iterator is fully
    consumed before its end marker, and each write waits for pipe backpressure.
    """
    if inline_stress is not None and (kind != "simulation" or report_decoder is not None):
        raise ValueError("RUST_STUDIO_INLINE_STRESS_REQUIRES_SIMULATION_REPORT")
    if inline_backtest_analysis is not None and kind != "backtest":
        raise ValueError("RUST_STUDIO_INLINE_ANALYSIS_REQUIRES_BACKTEST_REPORT")
    data_source = request.get("dataSource") or {}
    exit_rules = (workflow.get("runtimeSpecs") or {}).get("eeSpec") or {}
    protection_volume = any(rule.get("enabled") is not False and rule.get("semantic") == "protection.staged"
                            for rule in exit_rules.get("rules", ()))
    uploaded_bars = None
    if data_source.get("type") == "uploaded_dataset":
        uploaded_bars = json.dumps(data_source["bars"], ensure_ascii=False, separators=(",", ":"),
                                   allow_nan=False).encode("utf-8")
    # Fixed-width Arrow replay cannot express Chicago aggregation boundaries.
    # Use the existing pinned, checksummed typed stream for this graph.
    tracker = any(node.get("type") == "strategy.trend_tracker" and node.get("enabled") is True
                  for node in workflow.get("nodes", ()))
    if tracker:
        prepare_arrow = None
    daily_clock = _owned_daily_clock(request,start,end)
    plan = _encode_plan(
        kind=kind, run_id=run_id, workflow=workflow, request=request,
        start=start, end=end, request_identity=request_identity, report_only=report_only,
        chart=chart, backtest_metadata=backtest_metadata, execution_start=execution_start, inline_stress=inline_stress,
        simulation_order_reference=simulation_order_reference,
        simulation_execution_calibration=simulation_execution_calibration,
        inline_backtest_analysis=inline_backtest_analysis,
        effective_risk_spec=effective_risk_spec, account_configuration=account_configuration,
        daily_clock=daily_clock, source_history_receipt=source_history_receipt, uploaded_bars=uploaded_bars,
        candidate_workflow_hash=candidate_workflow_hash, candidate_source_identity=candidate_source_identity,
    )
    process = await asyncio.create_subprocess_exec(
        str(executable), "historical-studio-arrow" if prepare_arrow is not None else "historical-studio", str(output),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr = asyncio.create_task(process.stderr.read())
    header = b""
    try:
        _write_native_input(process.stdin, plan)
        await process.stdin.drain()
        header = await process.stdout.readline()
        arrow = None
        if prepare_arrow is not None:
            prefix = b"ARROW SOURCES "
            if not header.startswith(prefix):
                if not header or header.startswith(b"CPU_SECONDS "):
                    await process.wait()
                    raise _failure(await stderr, process.returncode)
                raise ValueError("RUST_STUDIO_UNEXPECTED_ARROW_RECEIPT")
            order = _named_sources(header, prefix, (request["symbols"][0], request["timeframe"]))
            arrow = prepare_arrow(order)
            descriptor = None
            if arrow is not None:
                descriptor = {"sources": arrow.sources}
                if arrow.redis_socket is not None:
                    descriptor["redisSocket"] = str(arrow.redis_socket)
                    descriptor["ttlSeconds"] = arrow.ttl_seconds
            _write_native_input(process.stdin, _pack_plan(descriptor))
            await process.stdin.drain()
            header = await process.stdout.readline()
        requested_frame = request.get("timeframe")
        width = _frame_width(requested_frame)
        single_frame = (requested_frame, width) if width is not None and header == f"READY {requested_frame}\n".encode() else None
        named_prefix = b"READY SOURCES "
        if arrow is not None and (header.startswith(named_prefix) or single_frame is not None or header == b"READY\n"):
            if arrow.redis_socket is None:
                async with aclosing(arrow.payloads()) as chunks:
                    async for payload in chunks:
                        _write_native_input(process.stdin, _LENGTH.pack(len(payload)))
                        _write_native_input(process.stdin, payload)
                        await process.stdin.drain()
            frames = ()
        elif header.startswith(named_prefix):
            primary = (request["symbols"][0], request["timeframe"])
            named = _named_sources(header, named_prefix, primary)
            for symbol, timeframe in named:
                if read_named_batches is not None:
                    bars = read_named_batches(symbol, timeframe)
                elif symbol == primary[0]:
                    bars = read_batches(timeframe)
                else:
                    raise ValueError("RUST_STUDIO_NAMED_MARKET_SOURCE_REQUIRED")
                identity = (symbol, timeframe)
                await _write_series(process.stdin, bars, _frame_width(timeframe),
                                    preserve_close_aliases=True, named_source=identity,
                                    daily_clock=daily_clock if identity == primary else None,
                                    mnq_daily=tracker and identity == ("MNQ", "1d") and identity != primary,
                                    protection_volume=protection_volume and identity == primary,
                                    prepared_trade_bars=read_named_batches is not None and uploaded_bars is None)
            frames = ()
        elif header == b"READY\n" and request.get("timeframe") == "1m":
            frames = _FRAMES
        elif single_frame is not None and request.get("timeframe") == single_frame[0]:
            frames = (single_frame,)
        elif not header or header.startswith(b"CPU_SECONDS "):
            await process.wait()
            raise _failure(await stderr, process.returncode)
        else:
            raise ValueError("RUST_STUDIO_UNEXPECTED_READY_RECEIPT")
        for timeframe, width in frames:
            await _write_series(process.stdin, read_batches(timeframe), width,
                                preserve_close_aliases=single_frame is not None, daily_clock=daily_clock,
                                protection_volume=protection_volume and timeframe == requested_frame)
        if uploaded_bars is not None:
            # Keep original request bytes with the full report without adding
            # them to the bounded execution-plan header.
            for offset in range(0, len(uploaded_bars), 64 * 1024):
                _write_native_input(process.stdin, uploaded_bars[offset:offset + 64 * 1024])
                await process.stdin.drain()
        process.stdin.close()
        if await process.wait() != 0:
            raise _failure(await stderr, process.returncode)
        if arrow is not None and arrow.redis_socket is None:
            await arrow.renew()
        report = await asyncio.to_thread(_read_report, output, run_id, report_decoder)
        if kind == "simulation" and report_decoder is None and end.microsecond:
            window = report.get("window")
            rounded = datetime.fromtimestamp(_window_epoch(end, lower_bound=False), UTC)
            if isinstance(window, dict) and window.get("endTime") in (
                rounded.isoformat(), rounded.isoformat().replace("+00:00", "Z"),
            ):
                # The native replay uses integral-second bars. Restore the
                # frozen inclusive bound only when the returned bound matches
                # the exact projection sent to the native process.
                window["endTime"] = end.astimezone(UTC).isoformat()
        if candidate_workflow_hash is not None:
            sidecar = await asyncio.to_thread((output / "candidate-ledger.json").read_bytes)
            ledger = json.loads(sidecar)
            if (ledger.get("sourceRunId") != run_id or ledger.get("coverageComplete") is not True
                    or ledger.get("upstreamStrategySpecRef") != {
                        "strategyId": request["workflowId"], "version": request["workflowVersion"],
                        "specHash": candidate_workflow_hash,
                    }
                    or ledger.get("sourceIdentity") != candidate_source_identity
                    or not isinstance(ledger.get("rows"), list) or not ledger["rows"]
                    or ledger.get("sourceSignalCount") != len(ledger["rows"])):
                raise ValueError("RUST_STUDIO_CANDIDATE_LEDGER_RECEIPT_INVALID")
            report["_nativeCandidateLedger"] = ledger
        if inline_stress is not None:
            sidecar = await asyncio.to_thread((output / "simulation-stress.json").read_bytes)
            analysis = json.loads(sidecar)
            if (analysis.get("report", {}).get("analysisId") != inline_stress["analysisId"]
                    or not isinstance(analysis.get("orders"), list)):
                raise ValueError("RUST_STUDIO_INLINE_STRESS_RECEIPT_INVALID")
            model_replay = any(request.get(field) is not None for field in (
                "mlDecisionOverlay", "mlSignalScoreOverlay", "mlTargetPositionOverlay",
            ))
            if (model_replay or candidate_workflow_hash is not None) and not all(
                isinstance(analysis.get("runtimeEvents", {}).get(name), list)
                for name in ("signals", "risks", "orders", "exits")
            ):
                raise ValueError("RUST_STUDIO_MODEL_RUNTIME_EVENTS_INVALID")
            report["_nativeInlineStress"] = analysis
        if inline_backtest_analysis is not None:
            sidecar = await asyncio.to_thread((output / "backtest-analysis.json").read_bytes)
            analysis = json.loads(sidecar)
            if (analysis.get("analysisId") != inline_backtest_analysis["analysisId"]
                    or analysis.get("source", {}).get("runId") != run_id):
                raise ValueError("RUST_STUDIO_INLINE_BACKTEST_ANALYSIS_RECEIPT_INVALID")
            if on_backtest_analysis is not None:
                on_backtest_analysis(analysis)
        return report
    except (BrokenPipeError, ConnectionResetError) as error:
        await process.wait()
        raise _failure(await stderr, process.returncode) from error
    finally:
        process.stdin.close()
        cpu_at_interrupt = 0.0
        if process.returncode is None:
            if on_cpu_seconds is not None:
                cpu_at_interrupt = _running_cpu_seconds(process.pid)
            with suppress(ProcessLookupError):
                process.kill()
        await process.wait()
        await stderr
        if on_cpu_seconds is not None:
            receipt = header + await process.stdout.read()
            on_cpu_seconds(_reported_cpu_seconds(receipt, cpu_at_interrupt))


async def run_prepared_portfolio(
    executable: Path,
    output: Path,
    *,
    plan: Mapping[str, Any],
    read_batches: Callable[[str, str], AsyncIterator[list[dict[str, Any]] | HistoricalBarColumns]],
    on_cpu_seconds: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Replay prepared workflows or signals on named, frozen market streams."""
    if plan.get("schema") != PREPARED_PORTFOLIO_PLAN_VERSION:
        raise ValueError("RUST_PORTFOLIO_PLAN_VERSION_MISMATCH")
    traded = [(source["symbol"], source["timeframe"]) for source in plan["sources"]]
    pairs = traded + [(source["symbol"], source["timeframe"]) for source in plan.get("contextSources", [])]
    widths = {timeframe: _frame_width(timeframe) for _, timeframe in pairs}
    if not pairs or any(width is None for width in widths.values()):
        raise ValueError("RUST_PORTFOLIO_UNSUPPORTED_SOURCES")
    packet = _pack_plan(plan)
    process = await asyncio.create_subprocess_exec(
        str(executable), "prepared-portfolio-stream", str(output),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stderr = asyncio.create_task(process.stderr.read())
    try:
        _write_native_input(process.stdin, packet)
        await process.stdin.drain()
        header = await process.stdout.readline()
        if not header or header.startswith(b"CPU_SECONDS "):
            await process.wait()
            raise _failure(await stderr, process.returncode)
        if json.loads(header) != {"schema": PREPARED_PORTFOLIO_PLAN_VERSION, "sources": [list(pair) for pair in pairs]}:
            raise ValueError("RUST_PORTFOLIO_SOURCE_RECEIPT_MISMATCH")
        chart_start = plan["start"] if plan.get("studioBacktest") is not None else None
        for symbol, timeframe in pairs:
            await _write_series(process.stdin, read_batches(symbol, timeframe), widths[timeframe],
                                preserve_close_aliases=True, named_source=(symbol, timeframe), columnar_flag=32,
                                chart_start=chart_start if (symbol, timeframe) in traded else None)
        process.stdin.close()
        if await process.wait() != 0:
            raise _failure(await stderr, process.returncode)
        report = await asyncio.to_thread(_decode_portfolio_report, output)
        if report["schema"] != "ati-prepared-shared-account-report.v1" or report["symbols"] != [symbol for symbol, _ in traded]:
            raise ValueError("RUST_PORTFOLIO_REPORT_IDENTITY_MISMATCH")
        return report
    except (BrokenPipeError, ConnectionResetError) as error:
        await process.wait()
        raise _failure(await stderr, process.returncode) from error
    finally:
        process.stdin.close()
        sampled = 0.0
        if process.returncode is None:
            if on_cpu_seconds is not None:
                sampled = _running_cpu_seconds(process.pid)
            with suppress(ProcessLookupError):
                process.kill()
        await process.wait()
        await stderr
        if on_cpu_seconds is not None:
            on_cpu_seconds(_reported_cpu_seconds(await process.stdout.read(), sampled))


def _reported_cpu_seconds(receipt: bytes, interrupted: float) -> float:
    for line in receipt.splitlines():
        if line.startswith(b"CPU_SECONDS "):
            with suppress(ValueError):
                seconds = float(line.removeprefix(b"CPU_SECONDS "))
                if math.isfinite(seconds) and seconds >= 0:
                    return seconds
    return interrupted


def _running_cpu_seconds(pid: int) -> float:
    # A terminating child cannot issue its receipt when the worker cancels it.
    # Sample its Linux user/system clock immediately before termination.
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return 0.0


def _failure(stderr: bytes, return_code: int | None = None) -> ValueError:
    detail = stderr.decode(errors="replace").strip()[:512]
    fallback = "RUST_STUDIO_PROCESS_FAILED" if return_code is None else f"RUST_STUDIO_PROCESS_FAILED: exitCode={return_code}"
    return ValueError(detail or fallback)


def _decode_portfolio_report(output: Path) -> dict[str, Any]:
    payload = output.read_bytes()
    try:
        from pydantic_core import from_json
    except ImportError:
        # Keep the existing SDK installation compatible with older Pydantic.
        return json.loads(payload)
    return from_json(payload, allow_inf_nan=False, cache_strings="keys")


def _read_report(
    output: Path, run_id: str, decoder: Callable[[bytes], _Report] | None = None,
) -> dict[str, Any] | _Report:
    payload = (output / "studio-report.json").read_bytes()
    if decoder is None:
        from pydantic_core import from_json

        report = from_json(payload, allow_inf_nan=False, cache_strings="keys")
        report_run_id = report.get("runId") if isinstance(report, dict) else None
    else:
        report = decoder(payload)
        report_run_id = getattr(report, "run_id", None)
    if report_run_id != run_id:
        raise ValueError("RUST_STUDIO_REPORT_IDENTITY_MISMATCH")
    return report
