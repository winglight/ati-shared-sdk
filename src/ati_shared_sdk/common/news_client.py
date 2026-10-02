"""Client helpers exposing high impact news flags for trading components."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Iterable, Mapping, Protocol, Sequence

import httpx

from ati_shared_sdk.common.news_schemas import NewsItem

__all__ = [
    "NewsImpactFlag",
    "NewsImpactClient",
    "NewsRepositoryProtocol",
    "NewsSignalExportClient",
]


class NewsRepositoryProtocol(Protocol):
    """Protocol describing the subset of repository features we rely on."""

    def iter_news(self) -> Sequence[NewsItem]:
        """Return an iterable of recently ingested news items."""


@dataclass(slots=True, frozen=True)
class NewsImpactFlag:
    """Signal emitted when a news item is deemed high impact."""

    symbol: str | None
    impact_score: float
    trigger: str
    published_at: datetime
    headline: str | None = None
    sentiment: float | None = None
    source: str | None = None
    scheduled_event: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    @property
    def is_global(self) -> bool:
        """Return ``True`` when the flag should halt all symbols."""

        return self.symbol is None


class NewsImpactClient:
    """Lightweight helper that derives high impact signals from stored news."""

    DEFAULT_SCHEDULED_KEYWORDS: tuple[str, ...] = (
        "earnings",
        "cpi",
        "fomc",
        "rate decision",
        "press conference",
        "guidance",
        "merger",
    )

    def __init__(
        self,
        repository: NewsRepositoryProtocol,
        *,
        sentiment_threshold: float = 0.7,
        lookback_minutes: int = 60,
        scheduled_event_keywords: Sequence[str] | None = None,
    ) -> None:
        if sentiment_threshold < 0:
            raise ValueError("sentiment_threshold must be non-negative")
        if lookback_minutes <= 0:
            raise ValueError("lookback_minutes must be positive")
        self._repository = repository
        self._sentiment_threshold = float(sentiment_threshold)
        self._lookback = int(lookback_minutes)
        if scheduled_event_keywords:
            normalized = tuple(keyword.strip().lower() for keyword in scheduled_event_keywords if keyword.strip())
            self._scheduled_keywords = normalized or self.DEFAULT_SCHEDULED_KEYWORDS
        else:
            self._scheduled_keywords = self.DEFAULT_SCHEDULED_KEYWORDS

    def get_high_impact_flags(
        self, *, symbol: str | None = None, now: datetime | None = None
    ) -> tuple[NewsImpactFlag, ...]:
        """Return high impact news flags scoped to ``symbol`` when provided."""

        current_time = self._normalize_datetime(now or datetime.now(UTC))
        cutoff = current_time - timedelta(minutes=self._lookback)
        requested_symbol = symbol.upper() if symbol else None

        items = self._repository.iter_news()
        flags: list[NewsImpactFlag] = []
        for item in items:
            published_at = self._normalize_datetime(item.published_at)
            if published_at < cutoff:
                continue

            if requested_symbol is not None:
                if not any(sym.upper() == requested_symbol for sym in item.symbols):
                    continue
                candidate_symbols: Iterable[str | None] = {requested_symbol}
            else:
                candidate_symbols = tuple(sym.upper() for sym in item.symbols) or (None,)

            triggers: list[str] = []
            sentiment_score = abs(float(item.sentiment))
            if sentiment_score >= self._sentiment_threshold:
                triggers.append(f"sentiment:{sentiment_score:.2f}")

            scheduled_event = self._detect_scheduled_event(item)
            if scheduled_event:
                triggers.append(f"event:{scheduled_event}")

            if not triggers:
                continue

            impact_score = max(sentiment_score, 1.0 if scheduled_event else 0.0)

            for candidate in candidate_symbols:
                flags.append(
                    NewsImpactFlag(
                        symbol=candidate,
                        impact_score=impact_score,
                        trigger=", ".join(triggers),
                        published_at=published_at,
                        headline=item.title,
                        sentiment=float(item.sentiment),
                        source=item.source,
                        scheduled_event=scheduled_event,
                        metadata={"id": item.id, "summary": item.summary},
                    )
                )

        flags.sort(key=lambda flag: (flag.impact_score, flag.published_at), reverse=True)
        return tuple(flags)

    def _detect_scheduled_event(self, item: NewsItem) -> str | None:
        haystack = f"{item.title} \n {item.summary}".lower()
        for keyword in self._scheduled_keywords:
            if keyword and keyword in haystack:
                return keyword
        return None

    @staticmethod
    def _normalize_datetime(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class NewsSignalExportClient:
    """HTTP client for exporting cached sentiment signals from the news service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None

    @property
    def base_url(self) -> str:
        return self._base_url

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def export_signals(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
        model_version: str | None = None,
    ) -> Sequence[Mapping[str, object]]:
        query = {
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
        }
        if model_version:
            query["model_version"] = model_version

        response = self._request("GET", "/news-service/news/signals/export", params=query)
        payload = response.get("signals", [])
        if not isinstance(payload, Sequence):
            return tuple()
        return tuple(entry for entry in payload if isinstance(entry, Mapping))

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
    ) -> Mapping[str, object]:
        client = self._ensure_client()
        response = client.request(method, path, params=params)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, Mapping):
            return payload
        return {}

    def _ensure_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client
