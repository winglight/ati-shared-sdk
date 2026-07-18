"""Shared helpers for chunked historical backfill requests."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterator, Mapping, MutableMapping

from ati_shared_sdk.common.market_data.history import (
    DEFAULT_HISTORY_BACKOFF_MULTIPLIER,
    DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    DEFAULT_HISTORY_MAX_SPAN,
    DEFAULT_HISTORY_RETRY_ATTEMPTS,
    DEFAULT_HISTORY_RETRY_DELAY,
    HistoryReplayConfig,
)
from ati_shared_sdk.data_layer import DataSourceError, DataSourceManagerProtocol, DataSubscriptionRequest
from .futures_contracts import (
    INDEX_FUTURE_ROOTS,
    QUARTERLY_CONTRACT_MONTHS,
    is_index_future_root,
    third_friday,
)

__all__ = [
    "DEFAULT_HISTORY_MAX_BARS_PER_REQUEST",
    "DEFAULT_HISTORY_MAX_SPAN",
    "DEFAULT_HISTORY_RETRY_ATTEMPTS",
    "DEFAULT_HISTORY_RETRY_DELAY",
    "DEFAULT_HISTORY_BACKOFF_MULTIPLIER",
    "HistoryReplayConfig",
    "iter_chunk_ranges",
    "iter_future_chunk_ranges",
    "load_history_with_backoff",
    "is_index_future_symbol",
]

def iter_chunk_ranges(
    start: datetime,
    end: datetime,
    interval: timedelta,
    *,
    max_bars: int = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    max_span: timedelta = DEFAULT_HISTORY_MAX_SPAN,
) -> Iterator[tuple[datetime, datetime]]:
    """Yield inclusive chunk ranges covering ``[start, end]`` without overlap."""

    if end < start:
        raise ValueError("end must be greater than or equal to start")
    if interval <= timedelta(0):
        raise ValueError("interval must be greater than zero")
    if max_bars < 1:
        raise ValueError("max_bars must be at least 1")
    if max_span <= timedelta(0):
        raise ValueError("max_span must be greater than zero")

    current_start = start
    while current_start <= end:
        limit_by_bars = current_start + interval * (max_bars - 1)
        limit_by_span = current_start + max_span

        chunk_end = min(end, limit_by_bars, limit_by_span)
        if chunk_end < current_start:
            chunk_end = current_start

        yield current_start, chunk_end

        if chunk_end >= end:
            break
        current_start = chunk_end + interval


def _get_expiry_dates(start_dt: datetime, end_dt: datetime) -> list[datetime]:
    """Return all quarterly expiry dates within (start_dt, end_dt)."""
    expiries = []
    current_year = start_dt.year
    while current_year <= end_dt.year:
        for month in QUARTERLY_CONTRACT_MONTHS:
            expiry_date = third_friday(current_year, month)
            dt = datetime(current_year, month, expiry_date.day, tzinfo=timezone.utc)
            if start_dt < dt < end_dt:
                expiries.append(dt)
        current_year += 1
    expiries.sort()
    return expiries


_INDEX_FUTURE_ROOTS: tuple[str, ...] = tuple(sorted(INDEX_FUTURE_ROOTS))


def is_index_future_symbol(symbol: str) -> bool:
    return is_index_future_root(symbol)


def iter_future_chunk_ranges(
    start: datetime,
    end: datetime,
    interval: timedelta,
    *,
    max_bars: int = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    max_span: timedelta = DEFAULT_HISTORY_MAX_SPAN,
) -> Iterator[tuple[datetime, datetime]]:
    """
    Yield inclusive chunk ranges covering ``[start, end]``, split by quarterly expiries.
    """
    expiries = _get_expiry_dates(start, end)
    boundaries = sorted(list(set([start] + expiries + [end])))

    for i in range(len(boundaries) - 1):
        seg_start = boundaries[i]
        seg_end = boundaries[i + 1]
        if seg_end <= seg_start:
            continue
        yield from iter_chunk_ranges(
            seg_start, seg_end, interval, max_bars=max_bars, max_span=max_span
        )


async def load_history_with_backoff(
    manager: DataSourceManagerProtocol,
    base_request: DataSubscriptionRequest,
    *,
    start: datetime,
    end: datetime,
    interval: timedelta,
    config: HistoryReplayConfig | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    logger: Any | None = None,
) -> list[Mapping[str, Any]]:
    """Replay history for ``base_request`` using chunked requests with retries."""

    if config is None:
        config = HistoryReplayConfig()

    max_bars = max(1, int(config.max_bars_per_request))
    retry_attempts = max(1, int(config.retry_attempts))
    retry_delay = max(0.0, float(config.retry_delay))
    backoff_multiplier = max(1.0, float(config.backoff_multiplier))
    max_span = config.max_span
    if not isinstance(max_span, timedelta):
        raise TypeError("config.max_span must be a timedelta")
    if max_span <= timedelta(0):
        raise ValueError("config.max_span must be positive")

    aggregated: list[Mapping[str, Any]] = []
    if is_index_future_symbol(base_request.symbol):
        chunk_iterator = iter_future_chunk_ranges(
            start,
            end,
            interval,
            max_bars=max_bars,
            max_span=max_span,
        )
    else:
        chunk_iterator = iter_chunk_ranges(
            start,
            end,
            interval,
            max_bars=max_bars,
            max_span=max_span,
        )

    chunk_ranges = list(chunk_iterator)

    if not chunk_ranges:
        return aggregated

    base_options = base_request.options or {}
    if isinstance(base_options, Mapping):
        options_template = dict(base_options)
    else:
        options_template = dict(base_options)

    for index, (chunk_start, chunk_end) in enumerate(chunk_ranges, start=1):
        attempt = 1
        delay = retry_delay
        while True:
            options: MutableMapping[str, Any] = dict(options_template)
            options.update({"start": chunk_start, "end": chunk_end})
            chunk_request = DataSubscriptionRequest(
                channel=base_request.channel,
                symbol=base_request.symbol,
                interval=base_request.interval,
                options=options,
            )
            try:
                result = await manager.history(chunk_request)
            except DataSourceError as exc:
                if attempt >= retry_attempts:
                    if logger is not None:
                        logger.error(
                            "Historical backfill chunk %s/%s failed for %s: %s",
                            index,
                            len(chunk_ranges),
                            base_request.symbol,
                            exc,
                        )
                    raise
                if logger is not None:
                    logger.warning(
                        "Historical backfill chunk %s/%s failed for %s (attempt %s/%s): %s. Retrying in %.2fs",
                        index,
                        len(chunk_ranges),
                        base_request.symbol,
                        attempt,
                        retry_attempts,
                        exc,
                        delay,
                    )
                await sleep(delay)
                attempt += 1
                delay *= backoff_multiplier
                continue
            if result:
                aggregated.extend(result)
            break

    return aggregated
