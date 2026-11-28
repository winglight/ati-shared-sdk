"""Bounded subprocess transport for the Rust Studio historical executor."""

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import aclosing, suppress
from datetime import datetime
from pathlib import Path
from struct import Struct
from typing import Any
from zoneinfo import ZoneInfo

HISTORICAL_PLAN_VERSION = "ati-studio-historical-plan.v1"

_FRAMES = (("15m", 900), ("5m", 300), ("1m", 60))
_LENGTH = Struct("<I")
_BAR = Struct("<qi5dB")
_MAX_BATCH = 8192
_MAX_PLAN_BYTES = 512 * 1024
_ZONE = ZoneInfo("America/New_York")


def _epoch(clock: datetime) -> int:
    if clock.utcoffset() is None or clock.microsecond:
        raise ValueError("RUST_STUDIO_CLOCK_INVALID")
    return int(clock.timestamp())


def _encode_plan(
    *, kind: str, run_id: str, workflow: Mapping[str, Any], request: Mapping[str, Any],
    start: datetime, end: datetime, request_identity: Mapping[str, Any] | None = None,
    report_only: bool = False, chart: Mapping[str, Any] | None = None,
    backtest_metadata: Mapping[str, Any] | None = None,
) -> bytes:
    payload = {
        "schemaVersion": HISTORICAL_PLAN_VERSION,
        "kind": kind,
        "runId": run_id,
        "workflow": workflow,
        "request": request,
        "start": _epoch(start),
        "end": _epoch(end),
        "requestIdentity": request_identity,
        "reportOnly": report_only,
        "chart": chart,
        "backtestMetadata": backtest_metadata,
    }
    if kind == "simulation" and request.get("timeframe") == "5m":
        from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk

        payload["riskSpec"] = compile_strategy_v3_risk((workflow.get("runtimeSpecs") or {}).get("riskSpec") or {})
    plan = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(plan) > _MAX_PLAN_BYTES:
        raise ValueError("RUST_STUDIO_PLAN_SIZE_INVALID")
    return _LENGTH.pack(len(plan)) + plan


async def check_historical_studio(
    executable: Path, *, kind: str, workflow: Mapping[str, Any],
    request: Mapping[str, Any], start: datetime, end: datetime,
) -> None:
    """Check task compatibility before queueing or preparing raw bars."""
    plan = _encode_plan(kind=kind, run_id="admission", workflow=workflow, request=request,
                        start=start, end=end)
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
    read_batches: Callable[[str], AsyncIterator[list[dict[str, Any]]]],
    request_identity: Mapping[str, Any] | None = None,
    report_only: bool = False,
    chart: Mapping[str, Any] | None = None,
    backtest_metadata: Mapping[str, Any] | None = None,
    on_cpu_seconds: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Submit one prepared task and read the native report after successful exit.

    The caller owns source binding and output storage. Each iterator is fully
    consumed before its end marker, and each write waits for pipe backpressure.
    """
    plan = _encode_plan(
        kind=kind, run_id=run_id, workflow=workflow, request=request,
        start=start, end=end, request_identity=request_identity, report_only=report_only,
        chart=chart, backtest_metadata=backtest_metadata,
    )
    process = await asyncio.create_subprocess_exec(
        str(executable), "historical-studio", str(output),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr = asyncio.create_task(process.stderr.read())
    header = b""
    try:
        process.stdin.write(plan)
        await process.stdin.drain()
        header = await process.stdout.readline()
        if header == b"READY\n" and request.get("timeframe") == "1m":
            frames = _FRAMES
        elif header == b"READY 5m\n" and request.get("timeframe") == "5m":
            frames = (("5m", 300),)
        elif not header:
            await process.wait()
            raise _failure(await stderr)
        else:
            raise ValueError("RUST_STUDIO_UNEXPECTED_READY_RECEIPT")
        for timeframe, width in frames:
            previous_hour = None
            offset = 0
            async with aclosing(read_batches(timeframe)) as batches:
                async for batch in batches:
                    if not 0 < len(batch) <= _MAX_BATCH:
                        raise ValueError("RUST_STUDIO_BATCH_SIZE_INVALID")
                    packet = bytearray(_LENGTH.size + len(batch) * _BAR.size)
                    _LENGTH.pack_into(packet, 0, len(batch))
                    for index, row in enumerate(batch):
                        label = _epoch(row["timestamp"])
                        close_epoch = label + width
                        for field in ("end", "availableAt", "available_at"):
                            if row.get(field) is not None and _epoch(row[field]) != close_epoch:
                                raise ValueError("RUST_STUDIO_BAR_CLOCK_UNSUPPORTED")
                        if row.get("closed") is False or row.get("is_closed") is False or row.get("isClosed") is False:
                            raise ValueError("RUST_STUDIO_UNCLOSED_BAR")
                        # New York changes its UTC offset at whole-hour UTC
                        # boundaries over the supported minute-bar history.
                        hour = close_epoch // 3600
                        if hour != previous_hour:
                            local = datetime.fromtimestamp(close_epoch, tz=_ZONE)
                            offset = int(local.utcoffset().total_seconds())
                            previous_hour = hour
                        seconds = (close_epoch + offset) % 86_400
                        flags = int(row.get("end") is not None) | (2 * int(row.get("isClosed") is True))
                        if header == b"READY 5m\n":
                            flags |= (4 * int(row.get("is_closed") is True)) | (8 * int(row.get("closed") is True))
                        _BAR.pack_into(
                            packet, _LENGTH.size + index * _BAR.size, label, seconds,
                            row["open"], row["high"], row["low"], row["close"], row["volume"], flags,
                        )
                    process.stdin.write(packet)
                    await process.stdin.drain()
            process.stdin.write(_LENGTH.pack(0))
            await process.stdin.drain()
        process.stdin.close()
        if await process.wait() != 0:
            raise _failure(await stderr)
        return await asyncio.to_thread(_read_report, output, run_id)
    except (BrokenPipeError, ConnectionResetError) as error:
        await process.wait()
        raise _failure(await stderr) from error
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


def _failure(stderr: bytes) -> ValueError:
    detail = stderr.decode(errors="replace").strip()[:512]
    return ValueError(detail or "RUST_STUDIO_PROCESS_FAILED")


def _read_report(output: Path, run_id: str) -> dict[str, Any]:
    with (output / "studio-report.json").open() as stream:
        report = json.load(stream)
    if not isinstance(report, dict) or report.get("runId") != run_id:
        raise ValueError("RUST_STUDIO_REPORT_IDENTITY_MISMATCH")
    return report
