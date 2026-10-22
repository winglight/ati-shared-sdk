"""ML adapter for the existing historical pipeline and shared Redis reader.

Only locators and compact clocks are retained. A synchronous SDK can iterate
the same bounded reader without building a task-specific raw-bar artifact.
"""
from __future__ import annotations

import asyncio
import bisect
import math
import queue
import threading
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlparse

from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.common.market_data.references import MarketDataReferenceError, StudioMarketDataReferenceReader, decode_reference_locator, validate_reference_read_semantics

BATCH_ROWS = 8192
REFERENCE_SCHEMA = "ml-market-data-reference.v2"


def redis_reference_manager(url: str) -> RedisClientManager:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise MarketDataReferenceError("Redis reference reader requires its own Redis URL")
    return RedisClientManager(RedisSettings(
        host=parsed.hostname, port=parsed.port or 6379, db=int(parsed.path.strip("/") or 0),
        password=unquote(parsed.password) if parsed.password else None,
        use_ssl=parsed.scheme == "rediss", socket_timeout=15, socket_connect_timeout=5,
        retry_enabled=False, retry_retries=1,
        extra_options={"username": unquote(parsed.username)} if parsed.username else {},
    ))


def _stamp(value: Any) -> datetime:
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise MarketDataReferenceError("reference clocks require timezone-aware values")
    return result.astimezone(UTC)


class ReferenceBarSequence(Sequence):
    """Bounded SDK compatibility view; one-page cache, compact timestamp index.

    Iterator state spans all pages. Random access selects its indexed time
    window, never a growing historical prefix. Slices over 8192 rows fail.
    No new Redis cache keys or on-disk OHLCV copies are created.
    """
    def __init__(self, locator: str, selection: dict[str, Any], manager: RedisClientManager, *, explicit_event_clocks: bool = False, microstructure_adapter=None):
        self.microstructure_adapter = microstructure_adapter
        if microstructure_adapter is not None:
            from ati_shared_sdk.common.market_data.read_semantics import microstructure_projection
            microstructure_projection(microstructure_adapter)
        self.explicit_event_clocks = explicit_event_clocks
        self.locator, self.selection, self.manager = locator, dict(selection), manager
        from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
        self.manifest = validate_reference_read_semantics(locator, required_version=BAR_READ_SEMANTICS_VERSION)
        if (self.manifest.get("sourceIdentityPinned") is not True
                or self.manifest.get("referencePreparationComplete") is not True
                or self.manifest.get("endExclusive") is not True):
            raise MarketDataReferenceError("ML reference requires complete pinned end-exclusive evidence")
        self.symbol = str(selection["symbol"]).upper()
        self.timeframe = str(selection["timeframe"]).lower()
        self.start, self.end = _stamp(selection["start"]), _stamp(selection["end"])
        key = f"{self.symbol}|{self.timeframe}"
        self.source_version = self.manifest["sourceDatasetVersions"][key]
        self.source_manifest = self.manifest["sourceManifestHashes"][key]
        self._clocks: list[datetime] | None = None
        self._page_number = None
        self._page: list[dict[str, Any]] = []

    def _batches(self, *, timing=False, start=None, end=None) -> Iterator[list[Any]]:
        # The SDK is synchronous and may be called inside an async service.
        # One owned thread/loop and queue slot bridge the existing async reader.
        messages: queue.Queue = queue.Queue(maxsize=1)
        stop = threading.Event()
        terminal = object()
        def emit(value):
            while not stop.is_set():
                try:
                    messages.put(value, timeout=.1)
                    return
                except queue.Full:
                    pass
        async def read():
            iterator = None
            try:
                reader = StudioMarketDataReferenceReader(self.manager)
                method = reader.iter_timestamp_batches if timing else reader.iter_bar_batches
                iterator = method(self.locator, symbol=self.symbol, timeframe=self.timeframe,
                    start=start or self.start, end=end or self.end,
                    source_version=self.source_version, source_manifest=self.source_manifest,
                    batch_size=BATCH_ROWS,
                    **({"strict_event_evidence":True} if self.explicit_event_clocks and not timing else {}),
                    **({"microstructure_adapter":self.microstructure_adapter} if self.microstructure_adapter is not None and not timing else {}))
                async for batch in iterator:
                    if stop.is_set(): break
                    emit(batch)
                emit(terminal)
            except BaseException as exc:
                emit(exc)
            finally:
                if iterator is not None: await iterator.aclose()
                await self.manager.close()
        thread = threading.Thread(target=lambda: asyncio.run(read()), name="redis-reference-reader", daemon=True)
        thread.start()
        try:
            while True:
                try: value = messages.get(timeout=25)
                except queue.Empty as exc:
                    raise MarketDataReferenceError("prepared Redis batch read timed out") from exc
                if value is terminal: break
                if isinstance(value, BaseException): raise value
                yield value
        finally:
            stop.set()
            thread.join(timeout=20)
            if thread.is_alive():
                raise MarketDataReferenceError("prepared Redis reader failed to close within its timeout budget")

    def _index(self):
        if self._clocks is None:
            clocks = []
            for batch in self._batches(timing=True):
                for stamp in batch:
                    if clocks and stamp <= clocks[-1]:
                        raise MarketDataReferenceError("prepared Redis clocks are duplicated or unordered")
                    clocks.append(stamp)
            if len(clocks) < 30:
                raise MarketDataReferenceError("dataset_market_bars_insufficient")
            self._clocks = clocks
        return self._clocks

    def __len__(self): return len(self._index())

    def iter_batches(self, *, start=None, end=None):
        """Stream normalized bounded pages through the same verified reader."""
        batches = self._batches(start=start, end=end)
        try:
            for batch in batches:
                yield [self._normalize(row) for row in batch]
        finally:
            batches.close()

    def _normalize(self, row):
        if getattr(self, "microstructure_adapter", None) is not None:
            from ati_shared_sdk.common.microstructure_features import MicrostructureAdapter, validate_source_bar, required_source_fields
            adapter = MicrostructureAdapter.model_validate(self.microstructure_adapter)
            return validate_source_bar(row, symbol=self.symbol, source_contract=adapter.source_contract,
                                       required_fields=required_source_fields(adapter.feature_ids))
        if self.explicit_event_clocks:
            from ati_shared_sdk.common.ivu_direction_adapter import validate_source_bar
            return validate_source_bar(row, symbol=self.symbol)
        result = dict(row)
        stamp = _stamp(row["timestamp"])
        result.update(symbol=self.symbol, timeframe=self.timeframe, timestamp=stamp, time=stamp)
        for name in ("open", "high", "low", "close", "volume"):
            value = float(row[name])
            if not math.isfinite(value): raise MarketDataReferenceError("dataset_bar_ohlcv_not_finite")
            result[name] = value
        # Availability/completion fields were validated on checksum-covered
        # Arrow. Preserve the source clocks, rather than inventing them.
        explicit = row.get("availableAt") or row.get("available_at") or row.get("end")
        if explicit is not None:
            result["availableAt"] = _stamp(explicit)
        else:
            # Historical intraday source files may project absent explicit
            # clocks. Retain the existing ML materializer's interval-end
            # semantics; requested-field metadata certifies the absence.
            unit, amount = self.timeframe[-1:], self.timeframe[:-1]
            if not amount.isdigit() or unit not in {"m","h","d"}:
                raise MarketDataReferenceError("dataset_timeframe_unsupported")
            result["availableAt"] = stamp + timedelta(seconds=int(amount)*{"m":60,"h":3600,"d":86400}[unit])
        return result

    def __iter__(self):
        batches = self._batches()
        try:
            for batch in batches:
                for row in batch: yield self._normalize(row)
        finally:
            batches.close()

    def __getitem__(self, index):
        clocks = self._index()
        if isinstance(index, slice):
            indices = range(*index.indices(len(clocks)))
            if len(indices) > BATCH_ROWS:
                raise MarketDataReferenceError("unbounded raw-bar slice is forbidden")
            return [self[i] for i in indices]
        if index < 0: index += len(clocks)
        if not 0 <= index < len(clocks): raise IndexError(index)
        number = index // BATCH_ROWS
        if number != self._page_number:
            first = number * BATCH_ROWS
            last = min(first + BATCH_ROWS, len(clocks))
            page = []
            batches = self._batches(start=clocks[first], end=min(self.end, clocks[last-1] + timedelta(microseconds=1)))
            try:
                for batch in batches: page.extend(self._normalize(row) for row in batch)
            finally: batches.close()
            if len(page) != last-first or [r["timestamp"] for r in page] != clocks[first:last]:
                raise MarketDataReferenceError("prepared page clock/count mismatch")
            self._page, self._page_number = page, number
        return dict(self._page[index % BATCH_ROWS])


class RedisReferenceMarketBarSource:
    """Production ML source; metadata over discovered HTTP, bars only Redis."""
    def __init__(self, query_client, manager):
        from ati_shared_sdk.common.market_data.preparation import HistoricalMarketDataPipeline
        self.query_client, self.manager = query_client, manager
        self.pipeline = HistoricalMarketDataPipeline(query_client=query_client,
            cache_reader=StudioMarketDataReferenceReader(manager))

    async def prepare_market_data_reference(self, symbol, timeframe, *, start, end,
            adjustment_view="raw", require_complete_coverage=True,
            source_bindings=None, source_evidence=None, microstructure_adapter=None):
        request = SimpleNamespace(symbols=[symbol], timeframe=timeframe, start_time=start, end_time=end,
            execution=SimpleNamespace(), market_data_snapshot_locator=None, market_data_pinned_read=True,
            market_data_source_bindings=source_bindings or {}, market_data_adjustment_view=adjustment_view,
            microstructure_adapter=microstructure_adapter)
        locator = await self.pipeline.prepare(request, [(symbol,timeframe)],
            require_complete_coverage=require_complete_coverage)
        manifest = decode_reference_locator(locator)
        if manifest.get("sourceIdentityPinned") is not True or manifest.get("endExclusive") is not True:
            raise MarketDataReferenceError("ML references require a pinned end-exclusive preparation")
        evidence = {k:manifest.get(k) for k in ("sourceDatasetVersions", "sourceManifestHashes", "datasetProfiles", "sourceIdentityPinned", "endExclusive")}
        if source_evidence is not None: source_evidence.update(evidence)
        return {"schemaVersion":REFERENCE_SCHEMA, "source":"studio-market-data.internal-query",
            "snapshotPolicy":"POINT_IN_TIME_QUERY", "coverageComplete":True,
            **({"microstructureAdapter":microstructure_adapter} if microstructure_adapter is not None else {}),
            "adjustmentView":adjustment_view, "sourceIdentity":evidence,
            "marketDataSelection":{"symbol":symbol,"timeframe":timeframe,"start":start.isoformat(),"end":end.isoformat()},
            "locator":locator, "rowCount":manifest["datasetRowCounts"][f"{symbol}|{timeframe}"]}

    async def fetch_bars(self, symbol, timeframe, **kwargs):
        reference = await self.prepare_market_data_reference(symbol,timeframe,**kwargs)
        return self.sequence(reference)

    def sequence(self, reference):
        result = ReferenceBarSequence(reference["locator"], reference["marketDataSelection"], self.manager,
                                      microstructure_adapter=reference.get("microstructureAdapter"))
        result.reference_payload = reference
        return result

    async def complete_market_sessions(self, *args, **kwargs):
        return await self.query_client.complete_market_sessions(*args, **kwargs)

    def __getattr__(self, name): return getattr(self.query_client, name)
