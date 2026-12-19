"""Chunked client for the Cloud-owned Studio market-data service."""

from __future__ import annotations

import json as json_module

from ati_shared_sdk.common.market_data.preparation_progress import preparation_step, preparation_source_page
from ati_shared_sdk.common.market_data.references import _MGET_BATCH_SIZE, _TIMESTAMP_BATCH_SIZE

import base64
import asyncio
import copy
import hashlib
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, get_args

import httpx

from ati_shared_sdk.common.market_data.historical_bar_model import HISTORICAL_MODEL_FIELDS, HISTORICAL_OBSERVED_FIELDS, is_historical_bar_model, normalize_historical_bar_model
from ati_shared_sdk.common.market_data.http_client import shared_async_client
from ati_shared_sdk.common.market_data.read_semantics import BAR_CONTEXT_SOURCE_FIELDS, BAR_READ_SEMANTICS_VERSION, BAR_REGIME_SOURCE_FIELDS, BAR_TIMING_FIELDS
from ati_shared_sdk.common.market_data.read_semantics import BAR_REVISION_FIELDS, DATABENTO_INTRADAY_CLOCK_FIELD, DATABENTO_INTRADAY_CLOCK_TIMEFRAMES, DATABENTO_TRADE_BARS_FIELD
from ati_shared_sdk.common.market_data.research_coverage import BAR_COVERAGE_POLICY, canonical_bar_coverage_policy, slice_bar_coverage, validate_source_bar_coverage
from ati_shared_sdk.common.market_data.source_identity import canonical_source_identity, source_identity_from_coverage
from ati_shared_sdk.redis_client.manager import RedisClientManager


_TRANSPORT_RETRY_DELAYS = (0.2, 0.5)
_DEFAULT_REFERENCE_PAGE_ROWS = _TIMESTAMP_BATCH_SIZE // _MGET_BATCH_SIZE
_REPLAYABLE_TRANSPORT_ERRORS = (
    httpx.ConnectError, httpx.ReadError, httpx.WriteError,
    httpx.TimeoutException, httpx.RemoteProtocolError,
)
_LOGGER = logging.getLogger(__name__)


_COVERAGE_CACHE_TTL_SECONDS = 30 * 24 * 60 * 60
_COVERAGE_CACHE_PREFIX = "cloud:studio-md:query:coverage:"
# Explicitly request completion evidence through both historical entry points,
# including during a rolling deployment with a service using older defaults.
_HISTORICAL_BAR_FIELDS = [
    "symbol", "timestamp", "open", "high", "low", "close", "volume",
    *BAR_TIMING_FIELDS,
]


@dataclass
class _CoverageFlight:
    task: asyncio.Task[dict[str, Any]]
    waiters: int = 0


class StudioMarketDataQueryError(RuntimeError):
    """Raised when a Cloud market-data query cannot be completed precisely."""

    def __init__(self, message: str, *, diagnostic_code: str | None = None,
                 http_status: int | None = None) -> None:
        super().__init__(message)
        self.diagnostic_code = diagnostic_code
        self.http_status = http_status


class StudioMarketDataQueryClient:
    def __init__(
        self,
        base_url: str = "",
        *,
        service_secret: str,
        timeout: float = 30.0,
        redis_manager: RedisClientManager | None = None,
        base_url_resolver: Callable[[], str | Awaitable[str | None] | None] | None = None,
        # Four reference payloads fit one existing 8192-row reader batch. This
        # reduces unrelated Arrow rows fetched by overlapping replay windows;
        # pagination still freezes the complete requested source history.
        max_rows: int = _DEFAULT_REFERENCE_PAGE_ROWS,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._base_url_resolver = base_url_resolver
        self._service_secret = service_secret.strip()
        self._timeout = max(1.0, float(timeout))
        self._redis_manager = redis_manager
        self._max_rows = min(max(int(max_rows), 1), 100_000)
        self._max_bytes = min(max(int(max_bytes), 1024), 64 * 1024 * 1024)
        self._coverage_flights: dict[str, _CoverageFlight] = {}

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url_resolver(
        self,
        resolver: Callable[[], str | Awaitable[str | None] | None] | None,
    ) -> None:
        self._base_url_resolver = resolver

    async def iter_bars(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start: datetime,
        end: datetime,
        adjustment_view: str = "raw",
        require_complete_coverage: bool = True,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        source_evidence: dict[str, Any] | None = None,
    ) -> AsyncIterator[tuple[str, str, list[dict[str, Any]]]]:
        normalized = [
            (str(symbol).strip().upper(), str(timeframe).removeprefix("bar_").strip().lower())
            for symbol, timeframe in datasets
        ]
        delivery_mode = "redis_ref" if self._redis_manager is not None else "inline"
        session = await self._request(
            "POST",
            "/internal/query/sessions",
            json={
                "datasets": [
                    _bound_dataset(symbol, timeframe, source_bindings) for symbol, timeframe in normalized
                ],
                "startTime": _utc(start).isoformat(),
                "endTime": _utc(end).isoformat(),
                "adjustmentView": adjustment_view,
                "fields": _HISTORICAL_BAR_FIELDS,
                "deliveryMode": delivery_mode,
                "maxRows": self._max_rows,
                "maxBytes": self._max_bytes,
                "requireCompleteCoverage": require_complete_coverage,
                **({"pinSourceIdentity":True,"endExclusive":True} if source_bindings else {}),
            },
        )
        session_id = str(session["sessionId"])
        try:
            _validate_source_bindings(session, normalized, source_bindings)
            if source_evidence is not None:
                source_evidence.update({k:session.get(k) for k in ("sourceDatasetVersions", "sourceManifestHashes", "datasetProfiles", "sourceIdentityPinned", "endExclusive")})
            cursor = str(session["cursor"])
            while cursor:
                chunk = await self._request(
                    "POST",
                    f"/internal/query/sessions/{session_id}/chunks/next",
                    json={"cursor": cursor},
                    replay_safe=session.get("sourceIdentityPinned") is True and adjustment_view == "raw",
                )
                if chunk.get("rowCount"):
                    payload = await self._chunk_payload(chunk)
                    rows = _decode_arrow(payload)
                    dataset_key = str(chunk.get("datasetKey") or "")
                    symbol, _, timeframe = dataset_key.partition("|")
                    yield symbol, timeframe, rows
                    await self._request(
                        "POST",
                        f"/internal/query/sessions/{session_id}/chunks/{chunk['chunkId']}/ack",
                        replay_safe=True,
                    )
                cursor = str(chunk.get("nextCursor") or "")
                if chunk.get("done"):
                    break
        finally:
            await self._close_reference_session(session)

    async def fetch_bars(
        self,
        symbol: str,
        timeframe: str,
        *,
        start: datetime,
        end: datetime,
        adjustment_view: str = "raw",
        require_complete_coverage: bool = True,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        source_evidence: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        bars: list[dict[str, Any]] = []
        async for _, _, rows in self.iter_bars(
            [(symbol, timeframe)],
            start=start,
            end=end,
            adjustment_view=adjustment_view,
            require_complete_coverage=require_complete_coverage,
            source_bindings=source_bindings, source_evidence=source_evidence,
        ):
            bars.extend(_normalize_bars(rows, symbol))
        return bars

    async def sample_bars_page(
        self, *, symbol: str, asset_class: str, timeframe: str,
        start: datetime, end: datetime, limit: int,
        session: dict[str, Any] | None = None, cursor: str | None = None,
        close_after: bool = False,
        source_binding: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """One bounded raw page via the existing service and Redis reference path.

        Caller owns authenticated, expiring pagination. Only compact, nonsecret
        session metadata escapes this client; a transport cursor is never public.
        No catalog mutations, provider requests, job creation or ASOF conversion.
        """
        import re
        from contextlib import suppress
        from datetime import timedelta
        from ati_shared_sdk.common.market_data.source_constants import MAX_BYTES, MAX_ROWS, SAMPLE_FIELDS, SampleTimeframe

        if (self._redis_manager is None or not 1 <= limit <= MAX_ROWS or
                not timedelta(0) < end - start <= timedelta(days=7) or
                timeframe not in get_args(SampleTimeframe) or start.tzinfo is None or end.tzinfo is None):
            raise StudioMarketDataQueryError("Invalid or unavailable bounded sample read")
        dataset_key = f"{symbol}|{timeframe}"
        binding = _sample_source_binding(source_binding, symbol, asset_class, timeframe)
        bindings = {dataset_key: binding} if binding else None
        created = None
        registered = None
        if session is None:
            if binding:
                registered = await self._sample_registered_source(
                    symbol=symbol, asset_class=asset_class, timeframe=timeframe,
                    start=start, end=end, binding=binding)
            created = await self._request("POST", "/internal/query/sessions", json={
                "datasets": [_bound_dataset(symbol, timeframe, bindings)],
                "startTime": _utc(start).isoformat(), "endTime": _utc(end).isoformat(),
                "fields": SAMPLE_FIELDS, "adjustmentView": "raw", "deliveryMode": "redis_ref",
                "maxRows": limit, "maxBytes": MAX_BYTES, "requireCompleteCoverage": False,
                **({"pinSourceIdentity": True, "endExclusive": True} if binding else {}),
            })
            session_id = str(created.get("sessionId") or "")
            session = {"sessionId": session_id,
                       "instrumentId": (created.get("datasetIdentities") or {}).get(dataset_key),
                       "datasetVersion": (created.get("datasetVersions") or {}).get(dataset_key),
                       "manifestHash": (created.get("manifestHashes") or {}).get(dataset_key),
                       "recordedProvider": (created.get("recordedProviders") or {}).get(dataset_key),
                       "logicalSchemaVersion": created.get("logicalSchemaVersion")}
            cursor = created.get("cursor")
        bound_session = session
        # Keep even encrypted continuations small and strip arbitrary upstream
        # metadata before it can be returned or retained by an MCP client.
        session = {
            "sessionId": session.get("sessionId"),
            "instrumentId": session.get("instrumentId"),
            "datasetVersion": session.get("datasetVersion") if re.fullmatch(r"mdv-[a-f0-9]{20}", str(session.get("datasetVersion") or "")) else None,
            "manifestHash": session.get("manifestHash") if re.fullmatch(r"[a-f0-9]{64}", str(session.get("manifestHash") or "")) else None,
            "recordedProvider": session.get("recordedProvider") if session.get("recordedProvider") in
                {"alpaca", "massive", "polygon", "binance", "okx", "ibkr"} else None,
            "logicalSchemaVersion": "market-bars.v1" if session.get("logicalSchemaVersion") == "market-bars.v1" else None,
        }
        session_id = str(session.get("sessionId") or "")
        if not re.fullmatch(r"mdq-[a-f0-9]{32}", session_id):
            raise StudioMarketDataQueryError("Invalid sample session")
        close = True
        try:
            if binding:
                if created is not None:
                    session.update(_sample_pinned_session(
                        created, dataset_key, binding, asset_class, registered))
                else:
                    session.update(_sample_pinned_continuation(bound_session, binding))
            elif bound_session.get("sourceIdentityPinned"):
                raise StudioMarketDataQueryError("Source-bound sample requires its exact binding")
            if session.get("instrumentId") != f"{asset_class}.{symbol}" or not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
                raise StudioMarketDataQueryError("Sample dataset identity is unavailable or mismatched")
            chunk = await self._request("POST", f"/internal/query/sessions/{session_id}/chunks/next",
                                        json={"cursor": cursor})
            if binding:
                _validate_pinned_chunk(chunk, session, {dataset_key})
                if chunk["datasetKey"] == dataset_key:
                    metadata = chunk["metadata"]
                    if (metadata.get("sourceIdentityPinned") is not True
                            or _selected_sample_source(metadata) != binding["sourceVersionId"]
                            or any(metadata.get(field) != session[field] for field in (
                                "datasetVersion", "manifestHash", "sourceDatasetVersion", "sourceManifestHash"))):
                        raise StudioMarketDataQueryError("Sample page source identity changed")
            count = chunk.get("rowCount")
            if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= limit:
                raise StudioMarketDataQueryError("Invalid sample row count")
            rows: list[dict[str, Any]] = []
            checksum = None
            if count:
                if chunk.get("datasetKey") != dataset_key or not re.fullmatch(r"[a-f0-9]{64}", str(chunk.get("checksum") or "")):
                    raise StudioMarketDataQueryError("Invalid sample dataset or checksum")
                if not 0 < int(chunk.get("byteSize") or 0) <= MAX_BYTES:
                    raise StudioMarketDataQueryError("Invalid sample payload size")
                payload = await self._chunk_payload(chunk)
                if len(payload) > MAX_BYTES:
                    raise StudioMarketDataQueryError("Sample payload exceeds limit")
                rows = _decode_arrow(payload)
                if len(rows) != count:
                    raise StudioMarketDataQueryError("Sample row count mismatch")
                checksum = chunk["checksum"]
                chunk_id = str(chunk.get("chunkId") or "")
                if not re.fullmatch(r"chunk-[a-f0-9]{32}", chunk_id):
                    raise StudioMarketDataQueryError("Invalid sample chunk")
                await self._request("POST", f"/internal/query/sessions/{session_id}/chunks/{chunk_id}/ack", replay_safe=True)
            next_cursor = None if chunk.get("done") else chunk.get("nextCursor")
            if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor or len(next_cursor) > 4096):
                raise StudioMarketDataQueryError("Invalid sample continuation")
            close = not next_cursor or close_after
            return {"rows": rows, "checksum": checksum, "session": session, "nextCursor": next_cursor}
        finally:
            if close:
                with suppress(StudioMarketDataQueryError):
                    await self._request("DELETE", f"/internal/query/sessions/{session_id}", tolerate_missing=True, replay_safe=True)

    async def _sample_registered_source(
        self, *, symbol: str, asset_class: str, timeframe: str,
        start: datetime, end: datetime, binding: Mapping[str, str],
    ) -> dict[str, Any]:
        """Resolve only the existing service-owned shared research catalog.

        It has no tenant ownership column. MCP permission/entitlement checks and
        tenant/user-bound continuations remain at the authenticated boundary.
        Never use a caller-supplied path, a private run, or a default/latest source.
        """
        cursor = None
        seen: set[str] = set()
        matched = None
        for _ in range(32):  # Metadata-only, bounded, and reject incomplete lookup.
            page = await self.source_bindings_catalog(
                symbol=symbol, timeframe=timeframe, cursor=cursor, limit=100)
            items = page.get("items")
            if not isinstance(items, list) or len(items) > 100:
                raise StudioMarketDataQueryError("Invalid registered source catalog")
            for item in items:
                if not isinstance(item, dict):
                    raise StudioMarketDataQueryError("Invalid registered source catalog")
                if any(item.get(field) != value for field, value in binding.items()):
                    continue
                if matched is not None or any(item.get(field) != value for field, value in {
                    "symbol": symbol, "timeframe": timeframe, "assetClass": asset_class,
                    "instrumentId": f"{asset_class}.{symbol}",
                }.items()):
                    raise StudioMarketDataQueryError("Ambiguous or mismatched registered source")
                try:
                    lower = datetime.fromisoformat(item["start"].replace("Z", "+00:00"))
                    upper = datetime.fromisoformat(item["endExclusive"].replace("Z", "+00:00"))
                    valid = lower.tzinfo is not None and upper.tzinfo is not None and lower <= start < end <= upper
                except (KeyError, ValueError, TypeError, AttributeError):
                    valid = False
                if not valid or not isinstance(item.get("attributes"), dict):
                    raise StudioMarketDataQueryError("Registered source does not cover the sample window")
                matched = item
            cursor = page.get("nextCursor")
            if cursor is None:
                if matched is None:
                    raise StudioMarketDataQueryError("Sample source is not registered")
                return matched
            if not isinstance(cursor, str) or not cursor or len(cursor) > 512 or cursor in seen:
                raise StudioMarketDataQueryError("Invalid registered source continuation")
            seen.add(cursor)
        raise StudioMarketDataQueryError("Registered source lookup exceeded its bounded limit")

    async def supported_research_markets(self) -> list[dict[str, Any]]:
        """Advertise persisted datasets from the existing compact catalog only."""
        response = await self._request(
            "GET", "/internal/catalog/summary", params={"view": "research_capabilities"},
        )
        markets: dict[str, dict[str, set[str]]] = {}
        for item in response.get("coverage", []):
            if not isinstance(item, Mapping) or item.get("status") not in {"ready", "incomplete"}:
                continue
            if item.get("status") == "incomplete" and int(item.get("rowCount") or 0) <= 0:
                continue
            # Global coverage gaps do not make every historical window unusable;
            # exact complete sessions are checked later for the chosen window.
            instrument_id = str(item.get("instrumentId") or "")
            asset_class, separator, instrument_symbol = instrument_id.partition(".")
            symbol = str(item.get("symbol") or "").strip().upper()
            timeframe = str(item.get("timeframe") or "").removeprefix("bar_").strip().lower()
            if not separator or not asset_class or instrument_symbol.upper() != symbol or not timeframe:
                continue
            if len(asset_class) > 64 or len(symbol) > 32 or len(timeframe) > 16:
                continue
            entry = markets.setdefault(asset_class, {})
            entry.setdefault(symbol, set()).add(timeframe)
        result = []
        for asset_class, symbols in sorted(markets.items()):
            # The contract represents a symbols × timeframes rectangle. Only
            # advertise periods common to the advertised symbols, never invent
            # unsupported cross-product combinations from a union.
            chosen = sorted(symbols)[:100]
            timeframes = set.intersection(*(symbols[symbol] for symbol in chosen))
            if timeframes:
                result.append({"assetClass": asset_class, "symbols": chosen, "timeframes": sorted(timeframes)[:30]})
        return result

    async def source_bindings_catalog(self, *, symbol=None, timeframe=None, cursor=None, limit=20):
        """Registered immutable choices, distinct from query-session versions."""
        return await self._request('GET', '/internal/catalog/source-bindings',
            params={k: v for k, v in {'symbol': symbol, 'timeframe': timeframe,
                'cursor': cursor, 'limit': limit}.items() if v is not None})

    async def dataset_coverage(
        self,
        datasets: Sequence[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        """Read small coverage metadata; this never creates a data query session."""

        requested = {
            (
                str(symbol).strip().upper(),
                str(timeframe).removeprefix("bar_").strip().lower(),
            )
            for symbol, timeframe in datasets
        }
        # Reuse the long-standing compact catalog endpoint. Audit R04 must not
        # depend on a newly introduced route because Studio and market-data can
        # be restarted/deployed independently.
        response = await self._request("GET", "/internal/catalog/summary")
        return [
            dict(item)
            for item in response.get("coverage", [])
            if isinstance(item, Mapping)
            and (
                str(item.get("symbol") or "").strip().upper(),
                str(item.get("timeframe") or "").removeprefix("bar_").strip().lower(),
            )
            in requested
        ]

    async def market_session_calendar(
        self, datasets: Sequence[tuple[str, str]], *, start: datetime, end: datetime,
        session: str, timezone_name: str, profile_start: datetime, profile_end: datetime,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Plan reserved dates from pinned profiles, without reading their bars.

        Only the authorized development/history interval opens a query session.
        Its certified calendar profiles define the full formal calendar locally;
        no next page, reference payload or coverage admission is requested here.
        """
        from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
        from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_calendar_query_end
        from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile

        normalized = sorted({(symbol.strip().upper(), timeframe.removeprefix("bar_").strip().lower())
                             for symbol, timeframe in datasets})
        if not normalized or not _utc(start) <= _utc(profile_start) < _utc(profile_end) <= _utc(end):
            raise ValueError("calendar profile query must remain within the authorized data window")
        query = await self._open_reference_session(
            normalized, start=profile_start, end=profile_end, adjustment_view="raw",
            require_complete_coverage=False, pin_source_identity=True, end_exclusive=True,
            **({"source_bindings": source_bindings} if source_bindings else {}),
        )
        try:
            context = _coverage_context(query, normalized, start=profile_start, end=profile_end,
                session=session, timezone_name=timezone_name, policy=BAR_COVERAGE_POLICY)
            calendars = []
            calendar_identities = {}
            for key, profile in context["datasets"].items():
                exact_profile = exact_session_profile(profile["calendar"], session,
                    profile["instrumentId"], profile["timeframe"])
                # Only calendar-only planning can discard the independently
                # evidenced closed year-end tail. Preserve the caller's full
                # civil scope and the strict data/session coverage contract.
                calendar_end = (cme_equity_calendar_query_end(start, end)
                    if exact_profile.name == "CME_EQUITY_GLOBEX_ETH" else end)
                accumulator = SessionCoverageAccumulator(
                    symbol=profile["symbol"], timeframe=profile["timeframe"],
                    instrument_id=profile["instrumentId"], calendar_code=profile["calendar"],
                    start=start, end=calendar_end, session=session, timezone_name=timezone_name,
                    source_version=profile["sourceDatasetVersion"], source_manifest=profile["sourceManifestHash"],
                )
                calendars.append({row["date"]: row for row in accumulator.calendar_sessions()})
                calendar_identities[key] = {field: accumulator.identity[field] for field in
                    ("calendarVersion", "calendarEvidenceHash", "calendarEvidenceBounds", "calendarEvidenceSources")
                    if field in accumulator.identity}
            return {"sessions": _common_session_calendar(calendars),
                "sourceIdentity": canonical_source_identity({
                    "sourceDatasetVersions": {key: profile["sourceDatasetVersion"] for key, profile in context["datasets"].items()},
                    "sourceManifestHashes": {key: profile["sourceManifestHash"] for key, profile in context["datasets"].items()},
                }, normalized),
                "calendarProfiles": {key: {**{field: profile[field] for field in
                    ("instrumentId", "calendar", "assetClass", "sourceDatasetVersion", "sourceManifestHash")},
                    **calendar_identities[key]}
                    for key, profile in context["datasets"].items()},
                "calendarOnly": True}
        finally:
            await self._close_reference_session(query)

    async def complete_market_session_snapshot(
        self, datasets: Sequence[tuple[str, str]], *, start: datetime, end: datetime,
        session: str, timezone_name: str, coverage_policy: Mapping[str, Any],
        dataset_roles: Mapping[str, str] | None = None,
        source_windows: Mapping[str, Mapping[str, str]] | None = None,
        expected_source_identity: Mapping[str, Mapping[str, str]] | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Freeze boundaries and raw identities from the same pinned observation."""
        canonical_bar_coverage_policy(coverage_policy)
        response = await self.market_session_coverage(
            datasets, start=start, end=end, session=session, timezone_name=timezone_name,
            coverage_policy=coverage_policy, dataset_roles=dataset_roles, source_windows=source_windows,
            expected_source_identity=expected_source_identity,
            **({"source_bindings": source_bindings} if source_bindings else {}),
        )
        try:
            coverage = validate_source_bar_coverage(
                response["coverage"], policy=coverage_policy, start=start, end=end,
                **({"source_windows": source_windows} if source_windows is not None else {}),
            )
        except ValueError:
            from ati_shared_sdk.common.market_data.coverage_diagnostics import CoverageAdmissionError
            if any(not row["coverageComplete"] for row in response["coverage"]):
                raise CoverageAdmissionError(response["coverage"]) from None
            raise
        # Preserve the existing boundary rule without dropping in-window gaps.
        sessions = [row for row in response["sessions"]
                    if _utc(datetime.fromisoformat(row["startTime"].replace("Z", "+00:00"))) >= _utc(start)
                    and _utc(datetime.fromisoformat(row["endTime"].replace("Z", "+00:00"))) <= _utc(end)]
        return {"sessions": sessions,
                "sourceIdentity": source_identity_from_coverage(coverage, datasets),
                "sourceBarCoverage": coverage}

    async def complete_market_sessions(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start: datetime,
        end: datetime,
        session: str,
        timezone_name: str,
        coverage_policy: Mapping[str, Any] | None = None,
        dataset_roles: Mapping[str, str] | None = None,
        source_windows: Mapping[str, Mapping[str, str]] | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
    ) -> list[dict[str, str]]:
        """Resolve complete exchange sessions; tolerance requires a frozen policy."""

        if source_bindings and (coverage_policy is not None or dataset_roles is not None or source_windows is not None):
            raise StudioMarketDataQueryError("Bound source calendar requires the exact source profile")
        if coverage_policy is not None:
            snapshot = await self.complete_market_session_snapshot(
                datasets, start=start, end=end, session=session, timezone_name=timezone_name,
                coverage_policy=coverage_policy, dataset_roles=dataset_roles, source_windows=source_windows,
            )
            return snapshot["sessions"]

        if dataset_roles is not None or source_windows is not None:
            raise StudioMarketDataQueryError("Role-aware context coverage requires a frozen bar coverage policy")
        calendars: list[dict[str, dict[str, str]]] = []
        for symbol, timeframe in datasets:
            response = await self._request(
                "GET",
                "/internal/catalog/complete-sessions",
                params={
                    "symbol": str(symbol).strip().upper(),
                    "timeframe": str(timeframe).removeprefix("bar_").strip().lower(),
                    "start_time": _utc(start).isoformat(),
                    "end_time": _utc(end).isoformat(),
                    "session": session,
                    "timezone_name": timezone_name,
                    **_calendar_binding(symbol, timeframe, source_bindings),
                },
            )
            if source_bindings:
                expected = (source_bindings.get(f"{symbol}|{timeframe}") or {}).get("sourceVersionId")
                if expected and response.get("sourceVersionId") != expected:
                    raise StudioMarketDataQueryError("Bound calendar source was not confirmed")
            calendars.append(
                {
                    str(item["date"]): {
                        "date": str(item["date"]),
                        "startTime": str(item["startTime"]),
                        "endTime": str(item["endTime"]),
                        **({"sessionOpen": str(item["sessionOpen"]), "sessionClose": str(item["sessionClose"])}
                           if item.get("sessionOpen") and item.get("sessionClose") else {}),
                        **({"matchingIntervals": copy.deepcopy(item["matchingIntervals"])}
                           if "matchingIntervals" in item else {}),
                    }
                    for item in response.get("sessions", [])
                    if isinstance(item, Mapping)
                }
            )
        if not calendars:
            return []
        common_dates = set(calendars[0])
        for calendar in calendars[1:]:
            common_dates.intersection_update(calendar)
        rows: list[dict[str, str]] = []
        for session_date in sorted(common_dates):
            entries = [calendar[session_date] for calendar in calendars]
            if any(item.get("matchingIntervals") != entries[0].get("matchingIntervals") for item in entries[1:]):
                raise ValueError("Source datasets disagree on expected exchange matching intervals")
            rows.append(
                {
                    "date": session_date,
                    "startTime": max(item["startTime"] for item in entries),
                    "endTime": min(item["endTime"] for item in entries),
                    **({"sessionOpen": max(item["sessionOpen"] for item in entries),
                        "sessionClose": min(item["sessionClose"] for item in entries)}
                       if all(item.get("sessionOpen") and item.get("sessionClose") for item in entries) else {}),
                    **({"matchingIntervals": copy.deepcopy(entries[0]["matchingIntervals"])}
                       if "matchingIntervals" in entries[0] else {}),
                }
            )
        return rows

    async def observed_market_coverage(
        self, datasets, *, start, end, dataset_roles=None, source_windows=None,
        source_bindings=None, coverage_policy=None, include_day_projection=False,
        timezone_name="UTC", **_legacy_annotations,
    ):
        """Read actual labels and causal clocks without a theoretical calendar.

        No source type/calendar identity is an admission requirement. The
        established reference reader still checks bytes, scope and row counts.
        Query sessions are closed on success, failure and cancellation.
        """
        from .observed_coverage import ObservedCoverageAccumulator, instant
        from .references import StudioMarketDataReferenceReader, encode_reference_locator
        from .context_coverage import canonical_context_source_windows
        normalized = sorted({(str(s).strip().upper(), str(t).removeprefix('bar_').strip().lower())
                             for s, t in datasets})
        if not normalized or instant(start) >= instant(end):
            raise ValueError('observed coverage requires datasets and a nonempty actual scope')
        roles = _canonical_dataset_roles(normalized, dataset_roles)
        windows = source_windows
        contexts = {key for key, role in (roles or {}).items() if role == 'HIGHER_CONTEXT'}
        if windows is not None and (not isinstance(windows, Mapping) or set(windows) != contexts):
            raise ValueError('actual context read windows must match requested context datasets')
        groups = {}
        for symbol, timeframe in normalized:
            key = f'{symbol}|{timeframe}'
            own = (windows or {}).get(key)
            bounds = (instant(own['startTime']), instant(own['endTime'])) if own else (instant(start), instant(end))
            if bounds[0] >= bounds[1] or bounds[1] > instant(end):
                raise ValueError('actual context read leaves requested end')
            groups.setdefault(bounds, []).append((symbol, timeframe))
        if type(include_day_projection) is not bool:
            raise ValueError('include_day_projection must be boolean')
        from .observed_days import ObservedDayProjection
        dataset_days, unknown_days = {}, {}
        result = []
        reader = StudioMarketDataReferenceReader(self._redis_manager)
        for (lower, upper), group in sorted(groups.items()):
            query = await self._open_reference_session(group, start=lower, end=upper,
                adjustment_view='raw', require_complete_coverage=False, end_exclusive=True,
                include_observed_revision=True,
                **({'source_bindings':source_bindings} if source_bindings else {}))
            try:
                manifest = await self._collect_reference_manifest(query, group, start=lower, end=upper,
                    adjustment_view='raw', end_exclusive=True)
                # Redis decodes whole Arrow chunks before filtering. Validate
                # every physical payload bound before the first actual read.
                for ref in manifest.get('references', []):
                    meta = ref.get('metadata') or {}
                    if (ref.get('datasetKey') not in {f'{s}|{t}' for s,t in group}
                            or not lower <= instant(meta.get('chunkStartTime')) <= instant(meta.get('chunkEndTime')) < upper):
                        raise ValueError('actual coverage physical chunk leaves authorized read window')
                locator = encode_reference_locator(manifest)
                for symbol, timeframe in group:
                    key = f'{symbol}|{timeframe}'
                    role = (roles or {}).get(key)
                    profile = (manifest.get('datasetProfiles') or {}).get(key) or {}
                    accumulator = ObservedCoverageAccumulator(symbol=symbol, timeframe=timeframe,
                        start=lower, end=upper, role=role,
                        calendar=profile.get('calendar') if isinstance(profile, Mapping) else None)
                    # Actual completion clocks are needed for context warmup,
                    # not calendar names nor a context-source identity tag.
                    days = ObservedDayProjection(start=lower, end=upper, timezone_name=timezone_name) if include_day_projection else None
                    timing = include_day_projection or role in {'PRIMARY', 'HIGHER_CONTEXT'}
                    batches = reader.iter_session_timing_batches if timing else reader.iter_timestamp_batches
                    async for batch in batches(locator, symbol=symbol, timeframe=timeframe, start=lower, end=upper,
                            source_version=(manifest.get('sourceDatasetVersions') or {}).get(key),
                            source_manifest=(manifest.get('sourceManifestHashes') or {}).get(key)):
                        if timing:
                            accumulator.add_timing_rows(batch)
                            if days is not None:
                                days.add_timing_rows(batch)
                        else:
                            accumulator.add_timestamps(batch)
                    if days is not None:
                        dataset_days[key] = days.finalize()
                        unknown_days[key] = days.unknown
                    row = accumulator.finalize()
                    from ati_shared_sdk.common.canonical_json import canonical_hash
                    physical = [{'checksum':ref['checksum'], 'rowCount':ref['rowCount'],
                        'chunkStartTime':ref['metadata']['chunkStartTime'],
                        'chunkEndTime':ref['metadata']['chunkEndTime']}
                        for ref in manifest.get('references', []) if ref['datasetKey'] == key]
                    row['observationManifestHash'] = canonical_hash({
                        'datasetKey':key, 'window':row['window'],
                        'references':sorted(physical, key=lambda ref:(ref['chunkStartTime'],ref['checksum'])),
                    })
                    # Preserve available transport metadata from this SAME
                    # physical read. It is informational, never an admission
                    # requirement or a second catalog lookup.
                    for source, target in (('sourceDatasetVersions','datasetVersion'), ('sourceManifestHashes','manifestHash')):
                        value = (manifest.get(source) or {}).get(key)
                        if isinstance(value, str) and value:
                            row[target] = value
                    if isinstance(profile, Mapping) and isinstance(profile.get('instrumentId'), str):
                        row['instrumentId'] = profile['instrumentId']
                    result.append(row)
            finally:
                await self._close_reference_session(query)
        return {'coverage': sorted(result, key=lambda row:row['datasetKey']),
                'coverageBasis':'OBSERVED_TIMESTAMPS', 'coverageComplete':None,
                **({'datasetDays':dataset_days, 'unknownDayObservationBars':unknown_days,
                    'sessions':next(iter(dataset_days.values())) if len(dataset_days)==1 else [],
                    'calendarProfiles':{}, 'calendarOnly':False, 'timezone':timezone_name}
                   if include_day_projection else {})}

    async def market_session_coverage(
        self, datasets: Sequence[tuple[str, str]], *, start: datetime, end: datetime,
        session: str, timezone_name: str,
        coverage_policy: Mapping[str, Any] | None = None,
        dataset_roles: Mapping[str, str] | None = None,
        source_windows: Mapping[str, Mapping[str, str]] | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        expected_source_identity: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Share identical in-flight preparation while keeping waiter cancellation isolated."""
        import exchange_calendars
        from ati_shared_sdk.common.market_data.session_coverage import RESEARCH_SESSION_COVERAGE_VERSION

        policy = canonical_bar_coverage_policy(BAR_COVERAGE_POLICY if coverage_policy is None else coverage_policy)
        normalized = sorted({
            (str(symbol).strip().upper(), str(timeframe).removeprefix("bar_").strip().lower())
            for symbol, timeframe in datasets
        })
        if not normalized:
            raise StudioMarketDataQueryError("Exact requested-window bar coverage requires source datasets")
        expected_identity = None  # Historical catalog versions are informational only.
        if start.tzinfo is None or end.tzinfo is None or _utc(start) >= _utc(end):
            raise StudioMarketDataQueryError("Exact bar coverage requires a valid timezone-aware window")
        roles = _canonical_dataset_roles(normalized, dataset_roles)
        from ati_shared_sdk.common.market_data.context_coverage import RESEARCH_CONTEXT_COVERAGE_VERSION, canonical_context_source_windows
        windows = canonical_context_source_windows(source_windows, dataset_roles=roles, start=start, end=end)
        key = json.dumps({
            "sourceBindings": source_bindings or {},
            "expectedSourceIdentity": expected_identity,
            "sourceWindows": windows, "datasetRoles": roles, "contextEvaluatorVersion": RESEARCH_CONTEXT_COVERAGE_VERSION,
            "readSemanticsVersion": BAR_READ_SEMANTICS_VERSION,
            "datasets": normalized, "start": _utc(start).isoformat(), "end": _utc(end).isoformat(),
            "session": session, "timezone": timezone_name, "policy": policy,
            "evaluatorVersion": RESEARCH_SESSION_COVERAGE_VERSION,
            "calendarLibraryVersion": exchange_calendars.__version__,
        }, sort_keys=True, separators=(",", ":"))
        flight = self._coverage_flights.get(key)
        if flight is None or flight.task.done():
            flight = _CoverageFlight(asyncio.create_task(self._market_session_coverage(
                normalized, start=start, end=end, session=session,
                timezone_name=timezone_name, coverage_policy=policy, dataset_roles=roles, source_windows=windows,
                source_bindings=source_bindings,
                expected_source_identity=expected_identity,
            )))
            self._coverage_flights[key] = flight
        flight.waiters += 1
        try:
            # One disconnected caller must not cancel another's preparation.
            return copy.deepcopy(await asyncio.shield(flight.task))
        finally:
            flight.waiters -= 1
            if not flight.waiters:
                if self._coverage_flights.get(key) is flight:
                    self._coverage_flights.pop(key)
                if not flight.task.done():
                    flight.task.cancel()
                # The last waiter owns cleanup. Finish DELETE even when its
                # cancellation interrupted a page read; retain no orphan task.
                with suppress(asyncio.CancelledError, Exception):
                    await flight.task

    async def _market_session_coverage(
        self, datasets: Sequence[tuple[str, str]], *, start: datetime, end: datetime,
        session: str, timezone_name: str,
        coverage_policy: Mapping[str, Any] | None = None,
        dataset_roles: Mapping[str, str] | None = None,
        source_windows: Mapping[str, Mapping[str, str]] | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        expected_source_identity: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Certify a whole requested window from existing Redis Arrow references.

        Session creation observes the current source identity. A compact evidence
        hit needs no chunk materialization; a miss follows the established
        query/next/ack/close lifecycle. Scoring reads only timestamps; context
        additionally reads bounded completion/source clocks. Explicit context
        windows use separate pinned sessions grouped by equal label bounds.
        """
        from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
        from ati_shared_sdk.common.market_data.context_coverage import ContextCoverageAccumulator, canonical_context_source_windows
        from ati_shared_sdk.common.market_data.references import MarketDataReferenceError, StudioMarketDataReferenceReader, encode_reference_locator

        policy = canonical_bar_coverage_policy(
            BAR_COVERAGE_POLICY if coverage_policy is None else coverage_policy
        )
        normalized = sorted({
            (str(symbol).strip().upper(), str(timeframe).removeprefix("bar_").strip().lower())
            for symbol, timeframe in datasets
        })
        if not normalized:
            raise StudioMarketDataQueryError("Exact requested-window bar coverage requires source datasets")
        if start.tzinfo is None or end.tzinfo is None or _utc(start) >= _utc(end):
            raise StudioMarketDataQueryError("Exact bar coverage requires a valid timezone-aware window")
        if self._redis_manager is None:
            raise StudioMarketDataQueryError("Redis is not configured for exact requested-window bar coverage", diagnostic_code="CACHE_REFERENCE_UNAVAILABLE")
        try:
            redis_client = await self._redis_manager.get_client()
        except Exception as exc:
            raise StudioMarketDataQueryError("Redis is unavailable for exact requested-window bar coverage", diagnostic_code="CACHE_REFERENCE_UNAVAILABLE") from exc
        roles = _canonical_dataset_roles(normalized, dataset_roles)
        windows = canonical_context_source_windows(source_windows, dataset_roles=roles, start=start, end=end)
        bounds = {
            f"{symbol}|{timeframe}": (
                datetime.fromisoformat(windows[f"{symbol}|{timeframe}"]["startTime"].replace("Z", "+00:00")),
                datetime.fromisoformat(windows[f"{symbol}|{timeframe}"]["endTime"].replace("Z", "+00:00")),
            ) if windows and f"{symbol}|{timeframe}" in windows else (_utc(start), _utc(end))
            for symbol, timeframe in normalized
        }
        groups: dict[tuple[datetime, datetime], list[tuple[str, str]]] = {}
        for dataset in normalized:
            groups.setdefault(bounds[f"{dataset[0]}|{dataset[1]}"], []).append(dataset)
        initial_context = None
        # A different context read window needs its own existing pinned query,
        # not a global read followed by local cropping. Group only equal bounds.
        # Open all groups before reading and always close them together.
        for attempt in range(2):
            opened = []
            try:
                contexts = []
                for (group_start, group_end), group_datasets in sorted(groups.items()):
                    group_roles = ({f"{symbol}|{timeframe}": roles[f"{symbol}|{timeframe}"]
                                    for symbol, timeframe in group_datasets} if roles is not None else None)
                    query_session = await self._open_reference_session(
                        group_datasets, start=group_start, end=group_end, adjustment_view="raw",
                        require_complete_coverage=False, pin_source_identity=True, end_exclusive=True,
                        **({"source_bindings": source_bindings} if source_bindings else {}),
                        include_context_source=bool(group_roles and "HIGHER_CONTEXT" in group_roles.values()),
                    )
                    opened.append((query_session, group_datasets, group_start, group_end))
                    contexts.append(_coverage_context(
                        query_session, group_datasets, start=group_start, end=group_end,
                        session=session, timezone_name=timezone_name, policy=policy, dataset_roles=group_roles,
                    ))
                context = (dict(contexts[0]) if len(contexts) == 1 else {
                    "queryGroups": contexts,
                    "datasets": {key: profile for item in contexts for key, profile in item["datasets"].items()},
                    "startTime": _utc(start).isoformat(), "endTime": _utc(end).isoformat(),
                    "datasetRoles": roles,
                })
                context["sourceWindows"] = windows
                from . import mnq_pause
                if any(mnq_pause.applies(key, *window) for key, window in bounds.items()):
                    context["pauseQuarantine"] = mnq_pause.VERSION
                accumulators = {}
                for key, profile in context["datasets"].items():
                    arguments = dict(
                        symbol=profile["symbol"], timeframe=profile["timeframe"],
                        instrument_id=profile["instrumentId"], calendar_code=profile["calendar"],
                        start=bounds[key][0], end=bounds[key][1], source_version=profile["sourceDatasetVersion"],
                        source_manifest=profile["sourceManifestHash"],
                    )
                    accumulators[key] = (ContextCoverageAccumulator(**arguments)
                        if roles is not None and roles[key] == "HIGHER_CONTEXT"
                        else SessionCoverageAccumulator(**arguments, session=session, timezone_name=timezone_name))
                expected = {key: accumulator.finalize() for key, accumulator in accumulators.items()}
                if roles is not None:
                    for key, item in expected.items():
                        item["coverageRole"] = roles[key]
                    context["nativeContextCalendars"] = {
                        key: {field: item["contextProof"][field] for field in
                              ("schemaVersion", "calendarVersion", "calendarEvidenceHash", "expectedSlotsHash")}
                        for key, item in expected.items() if roles[key] == "HIGHER_CONTEXT"
                    }
                if initial_context is not None and context != initial_context:
                    raise StudioMarketDataQueryError("Market-data source identity changed while renewing expired coverage references", diagnostic_code="SOURCE_IDENTITY_MISMATCH")
                initial_context = context
                cache_key = _COVERAGE_CACHE_PREFIX + hashlib.sha256(
                    json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                try:
                    cached = await redis_client.get(cache_key)
                except Exception as exc:
                    raise StudioMarketDataQueryError("Redis coverage evidence cache is unavailable", diagnostic_code="CACHE_REFERENCE_UNAVAILABLE") from exc
                if isinstance(cached, (str, bytes)):
                    try:
                        record = json.loads(cached)
                        if not isinstance(record, dict) or record.get("context") != context:
                            raise ValueError("cached coverage provenance does not match")
                        result = _certify_coverage_result(record.get("result"), expected, start=start, end=end)
                    except (ValueError, TypeError, KeyError):
                        # Corrupt/old metadata is a cache miss, never a count of
                        # absent bars. Rebuild from the pinned source references.
                        pass
                    else:
                        try:
                            await redis_client.expire(cache_key, _COVERAGE_CACHE_TTL_SECONDS)
                        except Exception as exc:
                            raise StudioMarketDataQueryError("Redis coverage evidence cache is unavailable", diagnostic_code="CACHE_REFERENCE_UNAVAILABLE") from exc
                        return result
                reader = StudioMarketDataReferenceReader(self._redis_manager)
                for query_session, group_datasets, group_start, group_end in opened:
                    manifest = await self._collect_reference_manifest(
                        query_session, group_datasets, start=group_start, end=group_end,
                        adjustment_view="raw", end_exclusive=True,
                    )
                    locator = encode_reference_locator(manifest)
                    for symbol, timeframe in group_datasets:
                        key = f"{symbol}|{timeframe}"
                        accumulator, profile = accumulators[key], context["datasets"][key]
                        is_context = isinstance(accumulator, ContextCoverageAccumulator)
                        read_batches = reader.iter_timing_batches if is_context else reader.iter_timestamp_batches
                        async for batch in read_batches(
                            locator, symbol=symbol, timeframe=timeframe,
                            start=group_start, end=group_end, source_version=profile["sourceDatasetVersion"],
                            source_manifest=profile["sourceManifestHash"],
                        ):
                            if is_context:
                                accumulator.add_timing_rows(batch)
                            else:
                                accumulator.add_timestamps(batch)
                rows = [accumulators[key].finalize() for key in sorted(accumulators)]
                if roles is not None:
                    for item in rows:
                        item["coverageRole"] = roles[item["datasetKey"]]
                result = _certify_coverage_result(
                    {"coverage": rows},
                    expected, start=start, end=end,
                )
                try:
                    await redis_client.set(
                        cache_key, json.dumps({"context": context, "result": result}, separators=(",", ":")),
                        ex=_COVERAGE_CACHE_TTL_SECONDS,
                    )
                except Exception as exc:
                    raise StudioMarketDataQueryError("Redis coverage evidence cache is unavailable", diagnostic_code="CACHE_REFERENCE_UNAVAILABLE") from exc
                return result
            except MarketDataReferenceError as exc:
                if attempt == 0 and str(exc).startswith("prepared market-data payload expired:"):
                    continue
                raise StudioMarketDataQueryError(str(exc), diagnostic_code="CACHE_REFERENCE_UNAVAILABLE") from exc
            except (StudioMarketDataQueryError, ValueError):
                # Known local coverage errors remain meaningful; transport
                # failures already carry a safe diagnostic code.
                raise
            except Exception as exc:
                raise StudioMarketDataQueryError(
                    "Exact Redis coverage evidence could not be read",
                    diagnostic_code="CACHE_REFERENCE_UNAVAILABLE",
                ) from exc
            finally:
                for query_session, _, _, _ in opened:
                    await self._close_reference_session(query_session)
        raise StudioMarketDataQueryError("Prepared market-data references remain expired after renewal", diagnostic_code="CACHE_REFERENCE_UNAVAILABLE")

    async def validate_bound_source_window(
        self, datasets: Sequence[tuple[str, str]], *, start: datetime, end: datetime,
        adjustment_view: str, source_bindings: Mapping[str, Mapping[str, str]],
        require_complete_coverage: bool = False, pin_source_identity: bool = True,
        end_exclusive: bool = True,
    ) -> dict[str, Any]:
        """Verify registered scope and identities; full coverage stays in queued preparation.

        Source coverage origins are transported only from the server's observed
        catalog metadata. Missing metadata remains None, never the query start.
        Consumers requiring seed-origin proof must reject missing origins.
        """
        query_session = await self._open_reference_session(
            datasets, start=start, end=end, adjustment_view=adjustment_view,
            require_complete_coverage=require_complete_coverage,
            source_bindings=source_bindings, pin_source_identity=pin_source_identity,
            end_exclusive=end_exclusive,
        )
        try:
            return {field: query_session.get(field) for field in (
                "sourceIdentityPinned", "endExclusive", "datasetProfiles",
                "sourceDatasetVersions", "sourceManifestHashes", "sourceCoverageStartTimes",
            )}
        finally:
            await self._close_reference_session(query_session)

    async def prepare_references(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start: datetime,
        end: datetime,
        adjustment_view: str = "raw",
        require_complete_coverage: bool = True,
        required_coverage_start: datetime | None = None,
        required_coverage_end: datetime | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        pin_source_identity: bool = False,
        end_exclusive: bool = False,
        include_regime_source: bool = False,
        include_trade_bar_source: bool = False,
        record_selection_time: bool = False,
        microstructure_adapter: Mapping[str, Any] | None = None,
        daily_clock_owner_ref: str | None = None,
        historical_bar_model: Mapping[str, Any] | None = None,
        historical_evidence_authority: Mapping[str, Any] | None = None,
        resolved_evidence: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized = [
            (str(symbol).strip().upper(), str(timeframe).removeprefix("bar_").strip().lower())
            for symbol, timeframe in datasets
        ]
        preparation_step("opening_query_session")
        query_session = await self._open_reference_session(
            normalized, start=start, end=end, adjustment_view=adjustment_view,
            require_complete_coverage=require_complete_coverage,
            required_coverage_start=required_coverage_start, required_coverage_end=required_coverage_end,
            pin_source_identity=pin_source_identity, include_context_source=pin_source_identity,
            end_exclusive=end_exclusive, source_bindings=source_bindings,
            include_regime_source=include_regime_source,
            include_trade_bar_source=include_trade_bar_source,
            record_selection_time=record_selection_time,
            **({"microstructure_adapter":microstructure_adapter} if microstructure_adapter is not None else {}),
            daily_clock_owner_ref=daily_clock_owner_ref,
            historical_bar_model=historical_bar_model,
            **({"historical_evidence_authority": historical_evidence_authority,
                "resolved_evidence": resolved_evidence} if historical_evidence_authority is not None or resolved_evidence is not None else {}),
        )
        try:
            if end_exclusive and query_session.get("endExclusive") is not True:
                raise StudioMarketDataQueryError("Market-data service did not confirm the frozen end-exclusive context window")
            return await self._collect_reference_manifest(
                query_session, normalized, start=start, end=end, adjustment_view=adjustment_view,
                end_exclusive=end_exclusive,
            )
        finally:
            await self._close_reference_session(query_session)

    async def _open_reference_session(
        self, datasets: Sequence[tuple[str, str]], *, start: datetime, end: datetime,
        adjustment_view: str, require_complete_coverage: bool,
        required_coverage_start: datetime | None = None,
        required_coverage_end: datetime | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        pin_source_identity: bool = False, end_exclusive: bool = False,
        include_context_source: bool = False,
        include_observed_revision: bool = False,
        include_regime_source: bool = False,
        include_trade_bar_source: bool = False,
        record_selection_time: bool = False,
        microstructure_adapter: Mapping[str, Any] | None = None,
        daily_clock_owner_ref: str | None = None,
        historical_bar_model: Mapping[str, Any] | None = None,
        historical_evidence_authority: Mapping[str, Any] | None = None,
        resolved_evidence: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        model = normalize_historical_bar_model(historical_bar_model)
        payload: dict[str, Any] = {
            "datasets": [_bound_dataset(symbol, timeframe, source_bindings) for symbol, timeframe in datasets],
            "startTime": _utc(start).isoformat(), "endTime": _utc(end).isoformat(),
            "adjustmentView": adjustment_view, "deliveryMode": "redis_ref",
            "fields": [*_HISTORICAL_BAR_FIELDS, *(BAR_CONTEXT_SOURCE_FIELDS if include_context_source else ()),
                       *(BAR_REVISION_FIELDS if include_observed_revision else ()),
                       *(BAR_REGIME_SOURCE_FIELDS if include_regime_source else ())],
            "maxRows": self._max_rows, "maxBytes": self._max_bytes,
            "requireCompleteCoverage": require_complete_coverage,
        }
        if (not is_historical_bar_model(model)
                and any(timeframe in DATABENTO_INTRADAY_CLOCK_TIMEFRAMES for _, timeframe in datasets)):
            payload["fields"].extend((DATABENTO_INTRADAY_CLOCK_FIELD, *BAR_REVISION_FIELDS))
        if include_trade_bar_source and not is_historical_bar_model(model):
            payload["fields"].append(DATABENTO_TRADE_BARS_FIELD)
        if daily_clock_owner_ref is not None:
            from ati_shared_sdk.common.market_data.daily_clock_transport import DAILY_CLOCK_FIELDS
            if (len(datasets) != 1 or datasets[0][1] != "1d" or adjustment_view != "raw"
                    or not payload["datasets"][0].get("sourceVersionId") or is_historical_bar_model(model)):
                raise StudioMarketDataQueryError("daily_clock_requires_single_pinned_raw_daily_source")
            payload["dailyClockOwnerRef"] = daily_clock_owner_ref
            payload["fields"] = list(dict.fromkeys([*payload["fields"], *BAR_CONTEXT_SOURCE_FIELDS, *DAILY_CLOCK_FIELDS]))
            pin_source_identity = True
            end_exclusive = True
        if microstructure_adapter is not None:
            if adjustment_view != "raw":
                raise StudioMarketDataQueryError("microstructure_raw_adjustment_required")
            from ati_shared_sdk.common.market_data.read_semantics import microstructure_projection
            payload["fields"] = list(dict.fromkeys([*payload["fields"], *microstructure_projection(microstructure_adapter)]))
            pin_source_identity = True
            end_exclusive = True
        if is_historical_bar_model(model):
            payload["historicalBarModel"] = model
            payload["fields"] = list(dict.fromkeys([*payload["fields"], *HISTORICAL_MODEL_FIELDS, *HISTORICAL_OBSERVED_FIELDS]))
            pin_source_identity = True
            end_exclusive = True
        if source_bindings:
            pin_source_identity = True
            end_exclusive = True
        if pin_source_identity:
            payload["pinSourceIdentity"] = True
        if end_exclusive:
            payload["endExclusive"] = True
        if required_coverage_start is not None or required_coverage_end is not None:
            if required_coverage_start is None or required_coverage_end is None:
                raise ValueError("required coverage start and end must be provided together")
            payload["requiredCoverageStartTime"] = _utc(required_coverage_start).isoformat()
            payload["requiredCoverageEndTime"] = _utc(required_coverage_end).isoformat()
        # Persist the start of reference selection. Collection completion alone
        # cannot establish that a bar was closed when an earlier page was read.
        selection_started_at = datetime.now(UTC).isoformat() if include_regime_source or record_selection_time else None
        if model.get("sourceEvidenceId", "").startswith("hbe-"):
            from ati_shared_sdk.common.market_data.historical_bar_model import validate_historical_model_window
            if historical_evidence_authority is None or resolved_evidence is None:
                raise StudioMarketDataQueryError("historical_evidence_trusted_context_missing")
            for symbol, timeframe in datasets:
                validate_historical_model_window(model, symbol=symbol, timeframe=timeframe,
                    start=start, end=end, resolved_evidence=resolved_evidence)
        created = await self._request("POST", "/internal/query/sessions", json=payload,
            **({"historical_evidence_authority": historical_evidence_authority}
               if historical_evidence_authority is not None else {}))
        if selection_started_at is not None:
            created["referenceSelectionStartedAt"] = selection_started_at
        try:
            _validate_source_bindings(created, datasets, source_bindings)
            if daily_clock_owner_ref is not None:
                from ati_shared_sdk.common.market_data.daily_clock_transport import validate_owner_receipt, DAILY_CLOCK_PROJECTION_VERSION
                if (created.get("dailyClockProjectionVersion") != DAILY_CLOCK_PROJECTION_VERSION
                        or created.get("sourceIdentityPinned") is not True or created.get("endExclusive") is not True):
                    raise StudioMarketDataQueryError("daily_clock_query_projection_missing")
                validate_owner_receipt(created.get("dailyClockOwnerReceipt"), owner_ref=daily_clock_owner_ref,
                    source_version_id=payload["datasets"][0]["sourceVersionId"],
                    instrument_id=f"future.{datasets[0][0]}",start=start,end=end)
            elif created.get("dailyClockOwnerReceipt") is not None:
                raise StudioMarketDataQueryError("daily_clock_unexpected_owner_receipt")
            if normalize_historical_bar_model(created.get("historicalBarModel")) != model:
                raise StudioMarketDataQueryError("historical_bar_model_query_binding_mismatch")
            if model.get("sourceEvidenceId", "").startswith("hbe-"):
                attestations = created.get("historicalBarAttestations") or {}
                if not attestations or any(item.get("sourceEvidence") != resolved_evidence for item in attestations.values()):
                    raise StudioMarketDataQueryError("historical_evidence_owner_record_mismatch")
            if is_historical_bar_model(model) and not isinstance(created.get("historicalBarAttestations"), Mapping):
                raise StudioMarketDataQueryError("historical_bar_model_query_attestation_missing")
        except BaseException:
            await self._close_reference_session(created)
            raise
        return created

    async def _close_reference_session(self, query_session: Mapping[str, Any]) -> None:
        session_id = query_session.get("sessionId")
        if session_id:
            # Cleanup must not hide a source-integrity error or cancellation.
            with suppress(StudioMarketDataQueryError):
                await self._request("DELETE", f"/internal/query/sessions/{session_id}", tolerate_missing=True, replay_safe=True)

    async def _collect_reference_manifest(
        self, query_session: Mapping[str, Any], datasets: Sequence[tuple[str, str]], *,
        start: datetime, end: datetime, adjustment_view: str, end_exclusive: bool = False,
    ) -> dict[str, Any]:
        session_id = str(query_session["sessionId"])
        cursor = str(query_session["cursor"])
        references: list[dict[str, Any]] = []
        dataset_keys = {f"{symbol}|{timeframe}" for symbol, timeframe in datasets}
        pinned = query_session.get("sourceIdentityPinned") is True
        complete = False
        seen_cursors: set[str] = set()
        acknowledge_on_next = query_session.get("acknowledgeOnNext") is True
        pending_ack: str | None = None
        quarantined = set()
        while cursor:
            preparation_step("reading_reference_page", querySessionId=session_id)
            if cursor in seen_cursors:
                raise StudioMarketDataQueryError("Market-data reference preparation repeated a cursor")
            seen_cursors.add(cursor)
            chunk = await self._request(
                "POST", f"/internal/query/sessions/{session_id}/chunks/next",
                json={"cursor": cursor, **({"ackChunkId": pending_ack} if pending_ack else {})},
                replay_safe=pinned and adjustment_view == "raw",
            )
            pending_ack = None
            if pinned:
                _validate_pinned_chunk(chunk, query_session, dataset_keys)
            preparation_source_page(chunk.get('queryPerformance'))
            preparation_step("reference_page_received", reference_rows=int(chunk.get("rowCount") or 0), querySessionId=session_id)
            if chunk.get("rowCount"):
                if pinned and adjustment_view == "raw" and chunk.get("datasetKey") in {"MNQ|5m", "MNQ|1h"}:
                    from .mnq_pause import project_reference
                    chunk = await project_reference(self, chunk, quarantined)
                references.append({
                    "datasetKey": chunk["datasetKey"], "redisKey": chunk["redisKey"],
                    "checksum": chunk["checksum"], "rowCount": chunk["rowCount"],
                    "metadata": chunk.get("metadata") or {},
                })
                preparation_step("acknowledging_reference_page", querySessionId=session_id)
                if acknowledge_on_next and not chunk.get("done"):
                    pending_ack = chunk['chunkId']
                else:
                    await self._request("POST", f"/internal/query/sessions/{session_id}/chunks/{chunk['chunkId']}/ack", replay_safe=True)
            cursor = str(chunk.get("nextCursor") or "")
            if chunk.get("done"):
                complete = True
                break
        if pinned and not complete:
            raise StudioMarketDataQueryError("Pinned market-data reference preparation ended before completion")
        return {
            "datasets": list(datasets), "startTime": _utc(start).isoformat(), "endTime": _utc(end).isoformat(),
            "adjustmentView": adjustment_view,
            **({"dailyClockOwnerReceipt": copy.deepcopy(query_session["dailyClockOwnerReceipt"]),
                "dailyClockProjectionVersion": query_session["dailyClockProjectionVersion"]} if query_session.get("dailyClockOwnerReceipt") is not None else {}),
            **({"historicalBarModel": normalize_historical_bar_model(query_session["historicalBarModel"]),
                "historicalBarAttestations": copy.deepcopy(query_session.get("historicalBarAttestations", {}))}
               if is_historical_bar_model(query_session.get("historicalBarModel")) else {}),
            "endExclusive": query_session.get("endExclusive", end_exclusive) is True,
            "sourceIdentityPinned": pinned, "referencePreparationComplete": complete,
            **({"referenceSelectionStartedAtByDataset": {
                    key: query_session["referenceSelectionStartedAt"] for key in sorted(dataset_keys)},
                "referencePreparedAtByDataset": {
                    key: datetime.now(UTC).isoformat() for key in sorted(dataset_keys)} if complete else {}}
               if query_session.get("referenceSelectionStartedAt") else {}),
            "datasetRowCounts": {
                key: sum(int(reference["rowCount"]) for reference in references if reference["datasetKey"] == key)
                for key in sorted(dataset_keys)
            },
            "readSemanticsVersion": query_session.get("readSemanticsVersion"),
            # Source labels are observed catalog identities, never request hints
            # or the adjusted-view hashes carried by each transport payload.
            **{
                field: dict(query_session[field]) if isinstance(query_session.get(field), Mapping) else {}
                for field in (
                    "datasetVersions", "manifestHashes", "sourceDatasetVersions", "sourceManifestHashes",
                    "adjustmentIdentities", "datasetProfiles",
                    "sourceCoverageStartTimes",
                )
            },
            "adjustmentEvidence": {
                str(reference.get("datasetKey") or ""): {
                    "shareRatioActionCount": int((reference.get("metadata") or {}).get("shareRatioActionCount") or 0)
                }
                for reference in references
            },
            "references": references,
        }

    async def _chunk_payload(self, chunk: Mapping[str, Any]) -> bytes:
        encoded = chunk.get("payloadBase64")
        if isinstance(encoded, str) and encoded:
            payload = base64.b64decode(encoded)
        else:
            redis_key = str(chunk.get("redisKey") or "").strip()
            if not redis_key or self._redis_manager is None:
                raise StudioMarketDataQueryError(
                    "Market-data chunk did not provide the configured delivery reference"
                )
            redis_client = await self._redis_manager.get_client()
            from ati_shared_sdk.common.market_data.immutable_redis_read import read_immutable_payloads
            payload = await read_immutable_payloads(redis_client, [redis_key], many=False)
            if not isinstance(payload, bytes):
                raise StudioMarketDataQueryError(
                    f"Market-data Redis chunk is missing or expired: {redis_key}"
                )
        expected = str(chunk.get("checksum") or "")
        actual = hashlib.sha256(payload).hexdigest()
        if expected and actual != expected:
            raise StudioMarketDataQueryError("Market-data chunk checksum mismatch")
        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        tolerate_missing: bool = False,
        replay_safe: bool = False,
        historical_evidence_authority: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if historical_evidence_authority is not None and (method.upper(), path) != ("POST", "/internal/query/sessions"):
            raise ValueError("historical_evidence_authority_transport_scope_invalid")
        # Opt in only for pinned positional reads and idempotent lease cleanup.
        # Never retry session creation, source changes, HTTP rejection or a new
        # cursor. A lost response can leave a lease, but cannot advance a cursor.
        replay_safe = replay_safe and _replayable_query_request(method, path, json)
        base_url = await self._resolve_base_url()
        if not base_url:
            raise StudioMarketDataQueryError(
                "studio-market-data is unavailable in Cloud service discovery",
                diagnostic_code="DISCOVERY_UNAVAILABLE",
            )
        if not self._service_secret:
            raise StudioMarketDataQueryError(
                "Cloud service shared secret is not configured for studio-market-data",
                diagnostic_code="AUTH_UNAVAILABLE",
            )
        try:
            client = shared_async_client(httpx.AsyncClient)
            for attempt in range(len(_TRANSPORT_RETRY_DELAYS) + 1):
                try:
                    response = await client.request(
                        method,
                        f"{base_url}{path}",
                        headers={"x-cloud-service-secret": self._service_secret,
                            **({"x-cloud-historical-evidence-authority": json_module.dumps(dict(historical_evidence_authority), sort_keys=True, separators=(",", ":"))}
                               if historical_evidence_authority is not None else {})},
                        json=dict(json) if json is not None else None,
                        params=dict(params) if params is not None else None,
                        timeout=self._timeout,
                    )
                    break
                except _REPLAYABLE_TRANSPORT_ERRORS as exc:
                    if not replay_safe or attempt == len(_TRANSPORT_RETRY_DELAYS):
                        raise
                    # No cursor, credentials, URL or raw error text in retry logs.
                    _LOGGER.warning(
                        "market_data_transport_retry session=%s method=%s attempt=%d error_class=%s",
                        path.split("/")[4], method.upper(), attempt + 1, type(exc).__name__,
                    )
                    await asyncio.sleep(_TRANSPORT_RETRY_DELAYS[attempt])
        except httpx.HTTPError as exc:
            detail = " ".join(str(exc).split())
            error_name = exc.__class__.__name__
            reason = f"{error_name}: {detail}" if detail else error_name
            raise StudioMarketDataQueryError(
                f"studio-market-data {method.upper()} {path} failed: {reason}",
                diagnostic_code="REQUEST_TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "HTTP_REQUEST_FAILED",
            ) from exc
        if tolerate_missing and response.status_code in {404, 410}:
            return {}
        if response.is_error:
            try:
                detail = response.json().get("detail")
            except Exception:
                detail = response.text
            raise StudioMarketDataQueryError(
                f"studio-market-data rejected the query ({response.status_code}): {detail}",
                diagnostic_code="HTTP_REJECTED",
                http_status=response.status_code,
            )
        return response.json()

    async def _resolve_base_url(self) -> str:
        if self._base_url_resolver is not None:
            resolved = self._base_url_resolver()
            if inspect.isawaitable(resolved):
                resolved = await resolved
            if resolved:
                base_url = str(resolved).strip().rstrip("/")
                if not base_url.startswith(("http://", "https://")):
                    raise StudioMarketDataQueryError(
                        "studio-market-data discovery returned an invalid HTTP URL"
                    )
                self._base_url = base_url
        return self._base_url


def _replayable_query_request(method: str, path: str, payload: Mapping[str, Any] | None) -> bool:
    """Allow only the audited positional-read and lease-cleanup contracts."""
    root = r"/internal/query/sessions/mdq-[a-f0-9]{32}"
    if method == "POST" and re.fullmatch(root + r"/chunks/next", path):
        return (isinstance(payload, Mapping) and set(payload) in ({"cursor"}, {"cursor", "ackChunkId"})
                and isinstance(payload["cursor"], str) and bool(payload["cursor"])
                and ("ackChunkId" not in payload or isinstance(payload["ackChunkId"], str)
                     and re.fullmatch(r"chunk-[a-f0-9]{32}", payload["ackChunkId"]) is not None))
    if payload is not None:
        return False
    return bool(
        (method == "POST" and re.fullmatch(root + r"/chunks/chunk-[a-f0-9]{32}/ack", path))
        or (method == "DELETE" and re.fullmatch(root, path))
    )


def _canonical_dataset_roles(
    datasets: Sequence[tuple[str, str]], roles: Mapping[str, str] | None,
) -> dict[str, str] | None:
    if roles is None:
        return None
    keys = {f"{symbol}|{timeframe}" for symbol, timeframe in datasets}
    if (not isinstance(roles, Mapping) or set(roles) != keys
            or any(not isinstance(value, str) or value not in {"PRIMARY", "LOWER_DISTRIBUTION", "HIGHER_CONTEXT"} for value in roles.values())
            or "PRIMARY" not in roles.values()):
        raise StudioMarketDataQueryError("Research dataset roles must exactly match the validated source datasets")
    return {key: roles[key] for key in sorted(keys)}


def _coverage_context(
    query_session: Mapping[str, Any], datasets: Sequence[tuple[str, str]], *,
    start: datetime, end: datetime, session: str, timezone_name: str, policy: Mapping[str, Any],
    dataset_roles: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    import exchange_calendars
    from ati_shared_sdk.common.market_data.session_coverage import RESEARCH_SESSION_COVERAGE_VERSION

    def mismatch(message: str) -> None:
        raise StudioMarketDataQueryError(message, diagnostic_code="SOURCE_IDENTITY_MISMATCH")

    if (query_session.get("endExclusive") is not True
            or query_session.get("deliveryMode") != "redis_ref"
            or query_session.get("logicalSchemaVersion") != "market-bars.v1"):
        mismatch("Market-data service did not certify pinned end-exclusive Redis coverage preparation")
    if any(not isinstance(query_session.get(field), str) or not query_session[field]
           for field in ("sessionId", "cursor")):
        mismatch("Pinned market-data query session identity is unavailable")
    keys = {f"{symbol}|{timeframe}" for symbol, timeframe in datasets}
    for field in ("datasetProfiles",):
        values = query_session.get(field)
        if not isinstance(values, Mapping) or set(values) != keys:
            mismatch("Exact requested-window source identity or calendar profile is unavailable")
    profiles = {}
    for symbol, timeframe in datasets:
        key = f"{symbol}|{timeframe}"
        profile = query_session["datasetProfiles"][key]
        if not isinstance(profile, Mapping):
            mismatch("Exact source calendar profile is unavailable")
        for field in ("instrumentId", "calendar", "assetClass"):
            if not isinstance(profile.get(field), str) or not profile[field] or len(profile[field]) > 256:
                mismatch("Exact source calendar profile is unavailable")
        if profile["instrumentId"] != f"{profile['assetClass']}.{symbol}":
            mismatch("Exact source instrument and asset class are inconsistent")
        profiles[key] = {
            "symbol": symbol, "timeframe": timeframe,
            **{field: profile[field] for field in ("instrumentId", "calendar", "assetClass")},
            "datasetVersion": (query_session.get("datasetVersions") or {}).get(key),
            "manifestHash": (query_session.get("manifestHashes") or {}).get(key),
            "sourceDatasetVersion": (query_session.get("sourceDatasetVersions") or {}).get(key),
            "sourceManifestHash": (query_session.get("sourceManifestHashes") or {}).get(key),
        }
    if dataset_roles is not None and "HIGHER_CONTEXT" in dataset_roles.values():
        if query_session.get("readSemanticsVersion") != BAR_READ_SEMANTICS_VERSION:
            mismatch("Native context requires current market-data read semantics")
    from ati_shared_sdk.common.market_data.context_coverage import RESEARCH_CONTEXT_COVERAGE_VERSION
    return {
        "datasetRoles": dict(dataset_roles) if dataset_roles is not None else None,
        "contextEvaluatorVersion": RESEARCH_CONTEXT_COVERAGE_VERSION,
        "readSemanticsVersion": query_session.get("readSemanticsVersion"),
        "contextSourceProjection": list(BAR_CONTEXT_SOURCE_FIELDS) if dataset_roles and "HIGHER_CONTEXT" in dataset_roles.values() else [],
        "evaluatorVersion": RESEARCH_SESSION_COVERAGE_VERSION,
        "calendarLibraryVersion": exchange_calendars.__version__,
        "policy": dict(policy), "datasets": profiles,
        "startTime": _utc(start).isoformat(), "endTime": _utc(end).isoformat(),
        "session": session, "timezone": timezone_name,
        "adjustmentView": "raw", "endExclusive": True,
    }


def _validate_pinned_chunk(
    chunk: Mapping[str, Any], query_session: Mapping[str, Any], dataset_keys: set[str],
) -> None:
    metadata = chunk.get("metadata")
    count = chunk.get("rowCount")
    if (not isinstance(metadata, Mapping)
            or isinstance(count, bool) or not isinstance(count, int) or count < 0):
        raise StudioMarketDataQueryError("Uncertified pinned market-data reference chunk", diagnostic_code="SOURCE_IDENTITY_MISMATCH")
    if (not isinstance(chunk.get("done"), bool)
            or (chunk["done"] and chunk.get("nextCursor") is not None)
            or (not chunk["done"] and (not isinstance(chunk.get("nextCursor"), str) or not chunk["nextCursor"]))):
        raise StudioMarketDataQueryError("Pinned market-data chunk continuation is incomplete", diagnostic_code="SOURCE_IDENTITY_MISMATCH")
    key = chunk.get("datasetKey")
    if count == 0 and key == "" and chunk.get("done") is True:
        return
    if key not in dataset_keys:
        raise StudioMarketDataQueryError("Pinned market-data chunk dataset mismatch", diagnostic_code="SOURCE_IDENTITY_MISMATCH")


def _certify_coverage_result(
    result: Any, expected: Mapping[str, Mapping[str, Any]], *, start: datetime, end: datetime,
) -> dict[str, Any]:
    """Validate counts, missing grids, identities and every expected calendar day."""
    if not isinstance(result, Mapping) or not isinstance(result.get("coverage"), list):
        raise ValueError("Exact source bar coverage evidence is missing")
    coverage, calendars, seen = [], [], set()
    for evidence in result["coverage"]:
        if not isinstance(evidence, Mapping):
            raise ValueError("Invalid exact source bar coverage evidence")
        key = evidence.get("datasetKey")
        if key not in expected or key in seen:
            raise ValueError("Exact bar coverage source set does not match the requested datasets")
        seen.add(key)
        template = expected[key]
        for field in ("datasetKey", "symbol", "timeframe", "instrumentId",
                      "calendar", "sessionProfile", "session", "timezone", "window", "coverageRole",
                      "calendarVersion", "calendarEvidenceHash", "calendarEvidenceBounds", "calendarEvidenceSources"):
            if evidence.get(field) != template.get(field):
                raise ValueError("Exact bar coverage source identity or requested window mismatch")
        if template.get("coverageRole") == "HIGHER_CONTEXT":
            from ati_shared_sdk.common.market_data.context_coverage import validate_context_bar_coverage
            if evidence.get("scopeBasis") != "SOURCE_LABELS":
                raise ValueError("Native context query coverage must use source label bounds")
            checked = validate_context_bar_coverage(
                evidence, start=template["window"]["startTime"], end=template["window"]["endTime"],
                require_admitted=False,
            )
            for field in ("schemaVersion", "calendarVersion", "calendarEvidenceHash", "expectedSlotsHash",
                          "readSemanticsVersion", "sourceSemantics", "readWindow"):
                if checked["contextProof"].get(field) != template["contextProof"].get(field):
                    raise ValueError("Native context calendar or timing provenance mismatch")
            coverage.append(checked)
            continue
        checked = slice_bar_coverage(evidence, start=start, end=end)
        fields = ("date", "startTime", "endTime", "sessionOpen", "sessionClose", "expectedBars", "matchingIntervals")
        if ([{field: row.get(field) for field in fields} for row in checked["sessions"]]
                != [{field: row.get(field) for field in fields} for row in template["sessions"]]):
            raise ValueError("Exact bar coverage does not certify every expected session in the requested window")
        coverage.append(checked)
        calendar = {}
        for row in checked["sessions"]:
            day = row["date"]
            calendar[day] = {field: row[field] for field in
                             ("date", "startTime", "endTime", "sessionOpen", "sessionClose", "matchingIntervals")
                             if field in row}
        calendars.append(calendar)
    if seen != set(expected):
        raise ValueError("Exact bar coverage source set does not match the requested datasets")
    if not calendars:
        raise ValueError("Research coverage requires a primary scoring calendar")
    sessions = _common_session_calendar(calendars)
    if "sessions" in result and result["sessions"] != sessions:
        raise ValueError("Cached session summary disagrees with exact source coverage")
    return {"sessions": sessions, "coverage": coverage}


def _common_session_calendar(calendars: list[dict[str, dict[str, str]]]) -> list[dict[str, str]]:
    common = set(calendars[0])
    for calendar in calendars[1:]:
        common.intersection_update(calendar)
    sessions = []
    for day in sorted(common):
        entries = [calendar[day] for calendar in calendars]
        if any(any(row[field] != entries[0][field] for field in ("sessionOpen", "sessionClose")) for row in entries[1:]):
            raise ValueError("Source datasets disagree on expected exchange session bounds")
        if any(row.get("matchingIntervals") != entries[0].get("matchingIntervals") for row in entries[1:]):
            raise ValueError("Source datasets disagree on expected exchange matching intervals")
        sessions.append({**entries[0], "startTime": max(row["startTime"] for row in entries),
                         "endTime": min(row["endTime"] for row in entries)})
    return sessions


def _decode_arrow(payload: bytes) -> list[dict[str, Any]]:
    try:
        import pyarrow as pa
    except ImportError as exc:
        raise StudioMarketDataQueryError(
            "pyarrow is required for Studio market-data chunks"
        ) from exc
    try:
        with pa.ipc.open_stream(payload) as reader:
            return reader.read_all().to_pylist()
    except Exception as exc:
        raise StudioMarketDataQueryError("Invalid Arrow market-data chunk") from exc


def _normalize_bars(
    rows: Sequence[Mapping[str, Any]],
    symbol: str,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in rows:
        timestamp = item.get("timestamp")
        if isinstance(timestamp, str):
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if not isinstance(timestamp, datetime):
            continue
        timestamp = _utc(timestamp)
        normalized.append(
            {
                **dict(item),
                "symbol": str(item.get("symbol") or symbol).upper(),
                "timestamp": timestamp,
                "time": timestamp,
                "open": float(item.get("open") or 0.0),
                "high": float(item.get("high") or 0.0),
                "low": float(item.get("low") or 0.0),
                "close": float(item.get("close") or 0.0),
                "volume": float(item.get("volume") or 0.0),
            }
        )
    return normalized


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


_SAMPLE_PROVENANCE_VALUES = {
    "provider": {"alpaca", "massive", "polygon", "binance", "okx", "ibkr", "databento"},
    "feed": {"sip", "iex", "delayed_sip", "otc"},
    "priceAdjustment": {"none", "raw", "unadjusted", "split_adjusted",
                        "splits_adjusted_dividends_unadjusted", "all"},
    "timestampConvention": {"bar_start", "bar_end"},
}


def _sample_source_binding(binding, symbol, asset_class, timeframe):
    if binding is None:
        return None
    if (not isinstance(binding, Mapping) or set(binding) != {"datasetId", "sourceVersionId"}
            or binding.get("datasetId") != f"bars:{asset_class}.{symbol}:{timeframe}:raw"
            or len(binding["datasetId"]) > 192
            or not isinstance(binding.get("sourceVersionId"), str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", binding["sourceVersionId"])):
        raise StudioMarketDataQueryError("Invalid sample source binding")
    return dict(binding)


def _selected_sample_source(profile):
    return profile.get("selectedRegistrySourceId", profile.get("sourceVersionId"))


def _sample_pinned_session(created, key, binding, asset_class, registered):
    symbol = key.partition("|")[0]
    if created.get("sourceIdentityPinned") is not True or created.get("endExclusive") is not True:
        raise StudioMarketDataQueryError("Pinned sample source or half-open window was not confirmed")
    for field in ("datasetProfiles", "datasetIdentities", "datasetVersions", "manifestHashes",
                  "sourceDatasetVersions", "sourceManifestHashes"):
        if not isinstance(created.get(field), Mapping) or set(created[field]) != {key}:
            raise StudioMarketDataQueryError("Incomplete sample source identity")
    profile = created["datasetProfiles"][key]
    if (not isinstance(profile, Mapping) or profile.get("instrumentId") != f"{asset_class}.{symbol}"
            or profile.get("assetClass") != asset_class
            or _selected_sample_source(profile) != binding["sourceVersionId"]
            or created["datasetIdentities"][key] != profile["instrumentId"]
            or profile.get("datasetId", binding["datasetId"]) != binding["datasetId"]):
        raise StudioMarketDataQueryError("Mismatched sample source profile")
    # Only whitelisted declarations that agree with the registered choice leave
    # this client. No connection IDs, provider configuration or storage metadata.
    attributes = registered["attributes"]
    for field in _SAMPLE_PROVENANCE_VALUES:
        observed = profile.get(field)
        # Legacy published OKX manifests declare bar_start, but their physical
        # files have no timestamp convention field. Keep it unknown in a sample.
        if field == "timestampConvention" and observed is None:
            continue
        if attributes.get(field) != observed:
            raise StudioMarketDataQueryError("Sample source provenance changed")
    provenance = {field: profile[field] for field, values in _SAMPLE_PROVENANCE_VALUES.items()
                  if isinstance(profile.get(field), str) and profile[field] in values}
    compact = {
        **binding, "sourceIdentityPinned": True, "endExclusive": True,
        "datasetVersion": created["datasetVersions"][key],
        "manifestHash": created["manifestHashes"][key],
        "sourceDatasetVersion": created["sourceDatasetVersions"][key],
        "sourceManifestHash": created["sourceManifestHashes"][key],
        "sourceProvenance": provenance,
    }
    return _sample_pinned_continuation(compact, binding)


def _sample_pinned_continuation(session, binding):
    if (session.get("sourceIdentityPinned") is not True or session.get("endExclusive") is not True
            or any(session.get(field) != value for field, value in binding.items())
            or not re.fullmatch(r"mdv-[a-f0-9]{20}", str(session.get("sourceDatasetVersion") or ""))
            or not re.fullmatch(r"[a-f0-9]{64}", str(session.get("sourceManifestHash") or ""))
            or session.get("datasetVersion") != session.get("sourceDatasetVersion")
            or session.get("manifestHash") != session.get("sourceManifestHash")):
        raise StudioMarketDataQueryError("Invalid pinned sample identity")
    provenance = session.get("sourceProvenance")
    if (not isinstance(provenance, dict) or set(provenance) - _SAMPLE_PROVENANCE_VALUES.keys()
            or any(not isinstance(value, str) or value not in _SAMPLE_PROVENANCE_VALUES[field]
                   for field, value in provenance.items())):
        raise StudioMarketDataQueryError("Invalid pinned sample provenance")
    return {**binding, "sourceIdentityPinned": True, "endExclusive": True,
            "sourceDatasetVersion": session["sourceDatasetVersion"],
            "sourceManifestHash": session["sourceManifestHash"],
            "sourceProvenance": dict(provenance),
            "recordedProvider": provenance.get("provider")}


def _bound_dataset(symbol, timeframe, bindings):
    binding = dict((bindings or {}).get(f"{symbol}|{timeframe}") or {})
    if set(binding) - {"sourceVersionId", "datasetId"} or any(not isinstance(v,str) or not v for v in binding.values()):
        raise StudioMarketDataQueryError("Invalid source binding")
    return {"symbol":symbol,"timeframe":timeframe,**binding}


def _calendar_binding(symbol, timeframe, bindings):
    bound = _bound_dataset(symbol, timeframe, bindings)
    return {target:bound[key] for key,target in (("sourceVersionId","source_version_id"),("datasetId","dataset_id")) if key in bound}


def _validate_source_bindings(session, datasets, bindings):
    for symbol,timeframe in datasets:
        key = f"{symbol}|{timeframe}"
        # Requested catalog identifiers are historical annotations, not proof of
        # readable bytes. The provider records the actual source independently;
        # never relabel its profile to satisfy a stale requested identifier.
        if (bindings or {}).get(key) and session.get("endExclusive") is not True:
            raise StudioMarketDataQueryError("Bound query window was not confirmed")



