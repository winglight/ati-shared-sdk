"""Bounded subprocess transport for the Rust Studio historical executor."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import aclosing, suppress
from datetime import datetime
from pathlib import Path
from struct import Struct
from typing import Any
from zoneinfo import ZoneInfo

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
) -> dict[str, Any]:
    """Submit one prepared task and read the native report after successful exit.

    The caller owns source binding and output storage. Each iterator is fully
    consumed before its end marker, and each write waits for pipe backpressure.
    """
    plan = json.dumps({
        "schemaVersion": "ati-studio-historical-plan.v1",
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
    }, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(plan) > _MAX_PLAN_BYTES:
        raise ValueError("RUST_STUDIO_PLAN_SIZE_INVALID")
    process = await asyncio.create_subprocess_exec(
        str(executable), "historical-studio", str(output),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr = asyncio.create_task(process.stderr.read())
    try:
        process.stdin.write(_LENGTH.pack(len(plan)) + plan)
        await process.stdin.drain()
        if await process.stdout.readline() != b"READY\n":
            await process.wait()
            raise _failure(await stderr)
        for timeframe, width in _FRAMES:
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
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.wait()
        await stderr


def _failure(stderr: bytes) -> ValueError:
    detail = stderr.decode(errors="replace").strip()[:512]
    return ValueError(detail or "RUST_STUDIO_PROCESS_FAILED")


def _read_report(output: Path, run_id: str) -> dict[str, Any]:
    with (output / "studio-report.json").open() as stream:
        report = json.load(stream)
    if not isinstance(report, dict) or report.get("runId") != run_id:
        raise ValueError("RUST_STUDIO_REPORT_IDENTITY_MISMATCH")
    return report
