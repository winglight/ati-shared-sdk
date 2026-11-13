"""Public API re-exports for market data client and models."""

from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
import re
import time as time_module
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, model_validator
from ati_shared_sdk.app_logging.context import ContextRequestIdManager
from ati_shared_sdk.common.service_client_retry import await_service_readiness

LOGGER = logging.getLogger(__name__)

_SENTINEL = object()
_LATEST_BAR_REQUEST_TIMEOUT_SECONDS = 12.0


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_timestamp(token: str) -> datetime | None:
    token = token.strip()
    if not token:
        return None

    candidates = [
        "%Y%m%d%H%M%S",
        "%Y%m%d%H%M",
        "%Y%m%d",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d_%H-%M-%S",
        "%Y-%m-%d",
    ]

    for fmt in candidates:
        try:
            parsed = datetime.strptime(token, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)

    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class MarketDataBarPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    timestamp: datetime = Field(...)
    start: datetime | None = Field(None)
    end: datetime | None = Field(None)
    is_closed: bool | None = Field(None)
    open: float = Field(...)
    high: float = Field(...)
    low: float = Field(...)
    close: float = Field(...)
    volume: float | None = Field(None)


class MarketDataRangeResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    symbol: str = Field(...)
    timeframe: str = Field(...)
    count: int = Field(..., ge=0)
    source_coverage: dict[str, Any] | None = Field(None, alias="sourceCoverage")
    items: list[MarketDataBarPayload] = Field(default_factory=list)
    start: datetime | None = Field(None)
    end: datetime | None = Field(None)


class MarketDataKlineResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    symbol: str = Field(...)
    timeframe: str = Field(...)
    interval_seconds: int = Field(..., gt=0)
    duration_seconds: int = Field(..., gt=0)
    count: int = Field(..., ge=0)
    items: list[MarketDataBarPayload] = Field(default_factory=list)
    end: datetime | None = Field(None)


class MarketDataAvailability(BaseModel):
    model_config = ConfigDict(extra="ignore")
    symbol: str = Field(...)
    data_type: str = Field(...)
    file_count: int = Field(..., ge=0)
    total_size: int = Field(..., ge=0)
    start: datetime | None = Field(None)
    end: datetime | None = Field(None)
    status: str = Field("ready")
    suggested_start: datetime | None = Field(None)
    suggested_end: datetime | None = Field(None)
    pending_backfill: bool = Field(False)
    backfill_job_id: str | None = Field(None)


class MarketDataOptionSnapshotResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    symbol: str = Field(...)
    contract: dict[str, Any] = Field(default_factory=dict)
    snapshot: dict[str, Any] = Field(default_factory=dict)
    generated_at: datetime | None = Field(None)


class MarketDataOptionChainResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    symbol: str = Field(...)
    generated_at: datetime | None = Field(None)
    underlying: dict[str, Any] = Field(default_factory=dict)
    parameter_set: dict[str, Any] = Field(default_factory=dict)
    selected_expiries: list[str] = Field(default_factory=list)
    selected_strikes: list[float] = Field(default_factory=list)
    contracts: list[dict[str, Any]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class MarketLatestBarResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str = Field("ok")
    reason: str | None = Field(None)
    timestamp: datetime | None = Field(None)
    open: float | None = Field(None)
    high: float | None = Field(None)
    low: float | None = Field(None)
    close: float | None = Field(None)
    volume: float | None = Field(None)
    subscription_id: str = Field(...)
    symbol: str = Field(...)
    metadata: dict[str, Any] | None = Field(None)


class MarketLatestDOMResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str = Field("ok")
    reason: str | None = Field(None)
    subscription_id: str = Field(...)
    symbol: str = Field(...)
    timestamp: datetime | None = Field(None)
    bids: list[dict[str, Any]] = Field(default_factory=list)
    asks: list[dict[str, Any]] = Field(default_factory=list)
    depth: int = Field(...)
    metadata: dict[str, Any] | None = Field(None)


class MarketLatestTickerResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str = Field("ok")
    reason: str | None = Field(None)
    subscription_id: str = Field(...)
    symbol: str = Field(...)
    timestamp: datetime | None = Field(None)
    bid: float | None = Field(None)
    ask: float | None = Field(None)
    last: float | None = Field(None)
    close: float | None = Field(None)
    bid_size: float | None = Field(None)
    ask_size: float | None = Field(None)
    last_size: float | None = Field(None)
    mid_price: float | None = Field(None)
    spread: float | None = Field(None)
    open: float | None = Field(None)
    high: float | None = Field(None)
    low: float | None = Field(None)
    volume: float | None = Field(None)
    metadata: dict[str, Any] | None = Field(None)


class MarketDataSubscriptionStartRequest(BaseModel):
    subscription_id: str | None = Field(None, min_length=1)
    owner_id: str | None = Field(None, min_length=1)
    source: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    sec_type: str | None = Field(None)
    exchange: str | None = Field(None)
    currency: str | None = Field(None)
    local_symbol: str | None = Field(None)
    enable_dom: bool = Field(True)
    enable_ticker: bool = Field(True)
    enable_latest_price: bool = Field(False)
    enable_bars: bool = Field(False)
    depth_rows: int | None = Field(None, ge=1)
    dom_channel: str | None = Field(None)
    ticker_channel: str | None = Field(None)
    latest_price_channel: str | None = Field(None)
    bar_channel: str | None = Field(None)
    dom_throttle_seconds: float | None = Field(None, ge=0)
    ticker_throttle_seconds: float | None = Field(None, ge=0)
    bar_throttle_seconds: float | None = Field(None, ge=0)
    ticker_snapshot: bool = Field(False)
    bar_size: str | None = Field(None)
    bar_timeframe: str | None = Field(None)
    bar_duration: str | None = Field(None)
    bar_what_to_show: str | None = Field(None)
    bar_use_rth: bool | None = Field(None)
    metadata: dict[str, Any] | None = Field(None)
    contract: dict[str, Any] | None = Field(None)
    force_restart: bool = Field(False)

    @model_validator(mode="after")
    def _validate_and_normalize_subscription_id(self) -> "MarketDataSubscriptionStartRequest":
        if self.enable_bars and not str(self.bar_timeframe or "").strip():
            raise ValueError("bar_timeframe is required when enable_bars=True")
        symbol = str(self.symbol or "").strip().upper()
        if not symbol:
            return self
        if self.enable_bars:
            timeframe = str(self.bar_timeframe or "").strip().lower()
            if timeframe and not timeframe.startswith("bar_"):
                timeframe = f"bar_{timeframe}"
            if timeframe:
                self.subscription_id = f"{symbol}|{timeframe}"
                return self
        self.subscription_id = symbol
        return self

    def to_payload(self) -> dict[str, Any]:
        allowed_fields = {
            "subscription_id",
            "owner_id",
            "source",
            "symbol",
            "sec_type",
            "exchange",
            "currency",
            "local_symbol",
            "enable_dom",
            "enable_ticker",
            "enable_latest_price",
            "enable_bars",
            "depth_rows",
            "dom_channel",
            "ticker_channel",
            "latest_price_channel",
            "bar_channel",
            "dom_throttle_seconds",
            "ticker_throttle_seconds",
            "bar_throttle_seconds",
            "ticker_snapshot",
            "bar_size",
            "bar_timeframe",
            "bar_duration",
            "bar_what_to_show",
            "bar_use_rth",
            "metadata",
            "contract",
            "force_restart",
        }
        payload = self.model_dump(include=allowed_fields, exclude_none=True)
        return payload


class MarketDataSymbolState(BaseModel):
    model_config = ConfigDict(extra="allow")
    symbol: str = Field(...)
    sec_type: str | None = Field(None)
    exchange: str | None = Field(None)
    currency: str | None = Field(None)
    local_symbol: str | None = Field(None)
    instrument_id: str | None = Field(
        None, validation_alias=AliasChoices("instrument_id", "instrumentId")
    )
    contract_id: int | str | None = Field(
        None,
        validation_alias=AliasChoices(
            "contract_id", "contractId", "con_id", "conId"
        ),
    )
    adapter_id: str | None = Field(
        None, validation_alias=AliasChoices("adapter_id", "adapterId")
    )
    asset_class: str | None = Field(
        None, validation_alias=AliasChoices("asset_class", "assetClass")
    )
    market_data_target_id: str | None = Field(
        None,
        validation_alias=AliasChoices("market_data_target_id", "marketDataTargetId"),
    )
    simplified: str | None = Field(None)


class MarketDataSubscriptionSubscriber(BaseModel):
    model_config = ConfigDict(extra="allow")
    owner_id: str = Field(...)
    source: str | None = Field(None)
    stream: str | None = Field(None)
    subscribed_at: datetime | str | int | float | None = Field(None)
    pushed_at: datetime | str | int | float | None = Field(None)
    metadata: dict[str, Any] | None = Field(None)


class MarketDataSubscriptionResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str = Field(...)
    subscription_id: str | None = Field(None)
    symbol: str | None = Field(None)
    sec_type: str | None = Field(None)
    exchange: str | None = Field(None)
    currency: str | None = Field(None)
    local_symbol: str | None = Field(None)
    symbol_state: MarketDataSymbolState | None = Field(None)
    enable_dom: bool | None = Field(None)
    enable_ticker: bool | None = Field(None)
    enable_latest_price: bool | None = Field(None)
    enable_bars: bool | None = Field(None)
    streams: dict[str, Any] | None = Field(None)
    metadata: dict[str, Any] = Field(default_factory=dict)
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    dom_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    ticker_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    latest_price_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    bar_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    stop_allowed: bool = Field(True)

    @classmethod
    def model_validate(
        cls, obj: Any, *args: Any, **kwargs: Any
    ) -> "MarketDataSubscriptionResponse":
        if isinstance(obj, Mapping):
            data = dict(obj)

            snapshots_value = data.pop("snapshots", None)
            if snapshots_value is not None and "streams" not in data:
                data["streams"] = snapshots_value

            def _normalize_stream_key(value: Any) -> str | None:
                if not isinstance(value, str):
                    return None
                token = value.strip().lower()
                if not token:
                    return None
                mapping = {
                    "latest_price": "latest_price",
                    "latest-price": "latest_price",
                    "market.price.latest": "latest_price",
                    "market_price_latest": "latest_price",
                    "latest_ticker": "ticker",
                    "ticker": "ticker",
                    "tickers": "ticker",
                    "market.ticker": "ticker",
                    "market_ticker": "ticker",
                    "latest_dom": "dom",
                    "dom": "dom",
                    "orderbook": "dom",
                    "market.dom": "dom",
                    "market_dom": "dom",
                    "book": "dom",
                    "latest_bar": "bars",
                    "bar": "bars",
                    "bars": "bars",
                    "market.bar": "bars",
                    "market.bars": "bars",
                    "historical": "historical",
                    "historical_bars": "historical",
                    "history": "historical",
                }
                return mapping.get(token, token)

            def _filter_by_stream(items: Any, stream: str) -> list[dict[str, Any]]:
                if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
                    return []
                normalized: list[dict[str, Any]] = []
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    entry = dict(item)
                    key = entry.get("stream")
                    if isinstance(key, str) and _normalize_stream_key(key) == stream:
                        normalized.append(entry)
                return normalized

            def _finalize_subscribers(items: Any, default_stream: str | None) -> list[dict[str, Any]]:
                if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
                    return []
                finalized: list[dict[str, Any]] = []
                for item in items:
                    if isinstance(item, Mapping):
                        payload = dict(item)
                        stream_value = payload.get("stream")
                        stream = (
                            _normalize_stream_key(stream_value)
                            if isinstance(stream_value, str)
                            else None
                        )
                        if stream is None and default_stream is not None:
                            payload["stream"] = default_stream
                        owner_value = payload.get("owner_id")
                        if isinstance(owner_value, str):
                            owner_token = owner_value.strip()
                            payload["owner_id"] = owner_token or owner_value
                        source_value = payload.get("source")
                        if isinstance(source_value, str):
                            source_token = source_value.strip()
                            payload["source"] = source_token or source_value
                        finalized.append(payload)
                return finalized

            subscribers_value = data.get("subscribers")
            dom_subscribers = data.get("dom_subscribers")
            ticker_subscribers = data.get("ticker_subscribers")
            latest_price_subscribers = data.get("latest_price_subscribers")
            bar_subscribers = data.get("bar_subscribers")

            if not dom_subscribers and subscribers_value:
                dom_subscribers = _filter_by_stream(subscribers_value, "dom")
            if not ticker_subscribers and subscribers_value:
                ticker_subscribers = _filter_by_stream(subscribers_value, "ticker")
            if not latest_price_subscribers and subscribers_value:
                latest_price_subscribers = _filter_by_stream(
                    subscribers_value, "latest_price"
                )
            if not bar_subscribers and subscribers_value:
                bar_subscribers = _filter_by_stream(subscribers_value, "bars")

            dom_subscribers = _finalize_subscribers(dom_subscribers, "dom")
            ticker_subscribers = _finalize_subscribers(ticker_subscribers, "ticker")
            latest_price_subscribers = _finalize_subscribers(
                latest_price_subscribers, "latest_price"
            )
            bar_subscribers = _finalize_subscribers(bar_subscribers, "bars")

            if not subscribers_value:
                combined_subscribers = (
                    list(dom_subscribers)
                    + list(ticker_subscribers)
                    + list(latest_price_subscribers)
                    + list(bar_subscribers)
                )
                data["subscribers"] = combined_subscribers
            else:
                data["subscribers"] = _finalize_subscribers(
                    subscribers_value, default_stream=None
                )

            data["dom_subscribers"] = dom_subscribers
            data["ticker_subscribers"] = ticker_subscribers
            data["latest_price_subscribers"] = latest_price_subscribers
            data["bar_subscribers"] = bar_subscribers

            if not isinstance(data.get("stop_allowed"), bool):
                data["stop_allowed"] = True

            obj = data
        return super().model_validate(obj, *args, **kwargs)


class MarketDataSubscriptionStopRequest(BaseModel):
    subscription_id: str | None = Field(None, min_length=1)
    symbol: str = Field(..., min_length=1)
    bar_timeframe: str | None = Field(None)
    sec_type: str | None = Field(None)
    exchange: str | None = Field(None)
    currency: str | None = Field(None)
    local_symbol: str | None = Field(None)
    owner_id: str = Field(..., min_length=1)
    source: str = Field(..., min_length=1)
    enable_dom: bool | None = Field(None)
    enable_ticker: bool | None = Field(None)
    enable_latest_price: bool | None = Field(None)
    enable_bars: bool | None = Field(None)

    @model_validator(mode="after")
    def _validate_payload(self) -> "MarketDataSubscriptionStopRequest":
        if not any(
            flag is False
            for flag in (
                self.enable_dom,
                self.enable_ticker,
                self.enable_latest_price,
                self.enable_bars,
            )
        ):
            raise ValueError(
                "At least one enable_* flag must be set to False in stop requests"
            )
        return self

    def to_payload(self) -> dict[str, Any]:
        allowed_fields = {
            "subscription_id",
            "symbol",
            "bar_timeframe",
            "sec_type",
            "exchange",
            "currency",
            "local_symbol",
            "owner_id",
            "source",
            "enable_dom",
            "enable_ticker",
            "enable_latest_price",
            "enable_bars",
        }
        return self.model_dump(include=allowed_fields, exclude_none=True)


class MarketDataHistoryCacheTarget(BaseModel):
    model_config = ConfigDict(extra="allow")
    symbol: str = Field(..., min_length=1)
    timeframe: str = Field(..., min_length=1)
    source: str | None = Field(None)
    strategy_id: str | None = Field(None)
    subscription_id: str | None = Field(None)
    metadata: dict[str, Any] = Field(default_factory=dict)


class MarketDataHistoryCacheSyncRequest(BaseModel):
    owner_id: str = Field("strategy-service", min_length=1)
    remove_missing: bool = Field(True)
    wait_for_warm: bool = Field(True)
    targets: list[MarketDataHistoryCacheTarget] = Field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class MarketDataSubscriptionStatusSubscriber(BaseModel):
    model_config = ConfigDict(extra="allow")
    owner_id: str = Field(...)
    source: str = Field(...)
    timeframe: str | None = Field(None)


class MarketDataSubscriptionStatus(BaseModel):
    model_config = ConfigDict(extra="allow")
    subscription_id: str | None = Field(None)
    symbol: str | None = Field(None)
    status: str | None = Field(None)
    enable_dom: bool = Field(False)
    enable_ticker: bool = Field(False)
    enable_latest_price: bool = Field(False)
    enable_bars: bool = Field(False)
    subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(default_factory=list)
    dom_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(default_factory=list)
    ticker_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(default_factory=list)
    latest_price_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(default_factory=list)
    bar_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(default_factory=list)
    historical_bars: list[dict[str, Any]] | None = Field(default=None)

    @classmethod
    def model_validate(
        cls, obj: Any, *args: Any, **kwargs: Any
    ) -> "MarketDataSubscriptionStatus":
        if isinstance(obj, Mapping):
            data = dict(obj)
            for key in (
                "enable_dom",
                "enable_ticker",
                "enable_latest_price",
                "enable_bars",
            ):
                value = data.get(key)
                if isinstance(value, bool):
                    continue
                if value is None:
                    data[key] = False
                elif isinstance(value, (int, float)):
                    data[key] = bool(value)
                elif isinstance(value, str):
                    token = value.strip().lower()
                    data[key] = token in {"1", "true", "yes", "enabled"}
            obj = data
        return super().model_validate(obj, *args, **kwargs)

    @model_validator(mode="after")
    def _validate_response(self) -> "MarketDataSubscriptionStatus":
        if not self.subscription_id and not self.symbol:
            raise ValueError(
                "Subscription status responses must include either a subscription_id or symbol"
            )
        return self


class MarketDataSubscriptionStopResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    subscription: MarketDataSubscriptionStatus = Field(...)

    @model_validator(mode="before")
    def _wrap_subscription(cls, data: Any) -> Mapping[str, Any] | Any:
        if isinstance(data, Mapping):
            if "subscription" not in data:
                return {"subscription": data}
        return data

    @property
    def subscription_id(self) -> str | None:
        return self.subscription.subscription_id

    @property
    def symbol(self) -> str | None:
        return self.subscription.symbol

    @property
    def status(self) -> str | None:
        return self.subscription.status

    @property
    def enable_dom(self) -> bool:
        return self.subscription.enable_dom

    @property
    def enable_ticker(self) -> bool:
        return self.subscription.enable_ticker

    @property
    def enable_latest_price(self) -> bool:
        return self.subscription.enable_latest_price

    @property
    def enable_bars(self) -> bool:
        return self.subscription.enable_bars

    @property
    def subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.subscribers

    @property
    def dom_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.dom_subscribers

    @property
    def ticker_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.ticker_subscribers

    @property
    def latest_price_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.latest_price_subscribers

    @property
    def bar_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.bar_subscribers

    @property
    def historical_bars(self) -> list[dict[str, Any]] | None:
        return self.subscription.historical_bars

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = super().model_dump(*args, **kwargs)
        if isinstance(payload, Mapping) and set(payload.keys()) == {"subscription"}:
            subscription_block = payload["subscription"]
            if isinstance(subscription_block, Mapping):
                return dict(subscription_block)
        return payload

    def model_dump_json(self, *args: Any, **kwargs: Any) -> str:
        return self.subscription.model_dump_json(*args, **kwargs)


class MarketDataSubscriptionSubscriberView(BaseModel):
    model_config = ConfigDict(extra="allow")
    stream: str | None = Field(None)
    owner_id: str = Field(...)
    source: str = Field(...)
    timeframe: str | None = Field(None)
    reference_count: int | None = Field(None, ge=0, exclude=True)
    name: str | None = Field(None)
    subscribed_at: datetime | None = Field(None)
    pushed_at: datetime | None = Field(None)
    features: dict[str, Any] | None = Field(None, exclude=True)
    attachments: list[dict[str, Any]] = Field(default_factory=list, exclude=True)
    metadata: dict[str, Any] | None = Field(None, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _coerce_payload(cls, value: Any) -> Any:
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            data = dict(value)
            metadata = data.get("metadata")
            if isinstance(metadata, Mapping):
                data["metadata"] = dict(metadata)
            features = data.get("features")
            if isinstance(features, Mapping):
                data["features"] = {
                    key: dict(val) if isinstance(val, Mapping) else val
                    for key, val in features.items()
                }
            attachments_value = data.get("attachments")
            attachments: list[dict[str, Any]] = []
            if isinstance(attachments_value, Mapping):
                attachments.append(dict(attachments_value))
            elif isinstance(attachments_value, Sequence) and not isinstance(
                attachments_value, (str, bytes, bytearray)
            ):
                for item in attachments_value:
                    if isinstance(item, Mapping):
                        attachments.append(dict(item))
                    elif item is not None:
                        attachments.append({"value": item})
            elif attachments_value is not None:
                attachments.append({"value": attachments_value})
            if attachments:
                data["attachments"] = attachments
            elif "attachments" in data:
                data.pop("attachments")

            subscribed_at_value = data.get("subscribed_at")
            epoch_subscribed: datetime | None = None
            if isinstance(subscribed_at_value, (int, float)):
                numeric = float(subscribed_at_value)
                if math.isfinite(numeric):
                    if abs(numeric) > 1_000_000_000_000:
                        numeric /= 1000.0
                    try:
                        epoch_subscribed = datetime.fromtimestamp(
                            numeric, tz=timezone.utc
                        )
                    except (OverflowError, OSError, ValueError):
                        epoch_subscribed = None
            if epoch_subscribed is not None:
                data["subscribed_at"] = epoch_subscribed
            elif isinstance(subscribed_at_value, datetime):
                if subscribed_at_value.tzinfo is None:
                    data["subscribed_at"] = subscribed_at_value.replace(
                        tzinfo=timezone.utc
                    )
            elif isinstance(subscribed_at_value, str):
                parsed = _parse_timestamp(subscribed_at_value)
                if parsed is not None:
                    data["subscribed_at"] = parsed
                else:
                    data.pop("subscribed_at", None)

            pushed_at_value = data.get("pushed_at")
            epoch_pushed: datetime | None = None
            if isinstance(pushed_at_value, (int, float)):
                numeric = float(pushed_at_value)
                if math.isfinite(numeric):
                    if abs(numeric) > 1_000_000_000_000:
                        numeric /= 1000.0
                    try:
                        epoch_pushed = datetime.fromtimestamp(numeric, tz=timezone.utc)
                    except (OverflowError, OSError, ValueError):
                        epoch_pushed = None
            if epoch_pushed is not None:
                data["pushed_at"] = epoch_pushed
            elif isinstance(pushed_at_value, datetime):
                if pushed_at_value.tzinfo is None:
                    data["pushed_at"] = pushed_at_value.replace(tzinfo=timezone.utc)
            elif isinstance(pushed_at_value, str):
                parsed = _parse_timestamp(pushed_at_value)
                if parsed is not None:
                    data["pushed_at"] = parsed
                else:
                    data.pop("pushed_at", None)

            for key in ("stream", "owner_id", "source", "name", "timeframe"):
                value_obj = data.get(key)
                if isinstance(value_obj, str):
                    stripped = value_obj.strip()
                    data[key] = stripped or None
            return data
        return value


class MarketDataSubscriptionConfig(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    symbol: str = Field(...)
    sec_type: str | None = Field(None)
    exchange: str | None = Field(None)
    currency: str | None = Field(None)
    local_symbol: str | None = Field(None)
    timeframe: str | None = Field(None)
    enable_dom: bool = Field(False)
    enable_ticker: bool = Field(False)
    enable_latest_price: bool = Field(False)
    enable_bars: bool = Field(False)
    symbol_state: MarketDataSymbolState | None = Field(
        None,
        validation_alias=AliasChoices("symbol_state", "symbol_metadata"),
        serialization_alias="symbol_metadata",
    )
    stop_allowed: bool = Field(True)
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list, exclude=True
    )
    dom_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    ticker_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    latest_price_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    bar_subscribers: list[MarketDataSubscriptionSubscriber] = Field(default_factory=list)
    streams: dict[str, Any] | None = Field(None)
    features: dict[str, Any] | None = Field(None)
    metadata: dict[str, Any] | None = Field(None)

    @classmethod
    def model_validate(
        cls, obj: Any, *args: Any, **kwargs: Any
    ) -> "MarketDataSubscriptionConfig":
        if isinstance(obj, Mapping):
            data = dict(obj)

            enable_block = data.get("enable")
            if isinstance(enable_block, Mapping):
                for key, field_name in (
                    ("dom", "enable_dom"),
                    ("ticker", "enable_ticker"),
                    ("latest_price", "enable_latest_price"),
                    ("bars", "enable_bars"),
                ):
                    if field_name in data:
                        continue
                    toggle = enable_block.get(key)
                    if isinstance(toggle, bool):
                        data[field_name] = toggle
                    elif toggle is not None:
                        data[field_name] = bool(toggle)

            metadata_value = data.get("metadata")
            if isinstance(metadata_value, Mapping):
                data["metadata"] = dict(metadata_value)

            features_value = data.get("features")
            if isinstance(features_value, Mapping):
                data["features"] = {
                    key: dict(val) if isinstance(val, Mapping) else val
                    for key, val in features_value.items()
                }
            elif features_value is None:
                data["features"] = None

            streams_value = data.get("streams")

            def _normalize_stream_key(value: Any) -> str | None:
                if not isinstance(value, str):
                    return None
                token = value.strip().lower()
                if not token:
                    return None
                mapping = {
                    "latest_price": "latest_price",
                    "latest-price": "latest_price",
                    "market.price.latest": "latest_price",
                    "market_price_latest": "latest_price",
                    "latest_ticker": "ticker",
                    "ticker": "ticker",
                    "tickers": "ticker",
                    "market.ticker": "ticker",
                    "market_ticker": "ticker",
                    "latest_dom": "dom",
                    "dom": "dom",
                    "orderbook": "dom",
                    "market.dom": "dom",
                    "market_dom": "dom",
                    "book": "dom",
                    "latest_bar": "bars",
                    "bar": "bars",
                    "bars": "bars",
                    "market.bar": "bars",
                    "market.bars": "bars",
                    "historical": "historical",
                    "historical_bars": "historical",
                    "history": "historical",
                }
                return mapping.get(token, token)

            if isinstance(streams_value, Mapping):
                data["streams"] = {
                    _normalize_stream_key(key) or key: (
                        dict(val) if isinstance(val, Mapping) else val
                    )
                    for key, val in streams_value.items()
                }
            elif isinstance(streams_value, Sequence) and not isinstance(
                streams_value, (str, bytes, bytearray)
            ):
                normalized_streams: dict[str, Any] = {}
                for entry in streams_value:
                    if not isinstance(entry, Mapping):
                        continue
                    stream_id = (
                        entry.get("stream")
                        or entry.get("stream_key")
                        or entry.get("stream_type")
                    )
                    normalized_key = _normalize_stream_key(stream_id)
                    if not normalized_key:
                        continue
                    normalized_streams[normalized_key] = dict(entry)
                data["streams"] = normalized_streams or None
            elif streams_value is not None:
                data["streams"] = {"value": streams_value}

            def _normalize_subscriber_collection(value: Any) -> list[Any]:
                if isinstance(value, MarketDataSubscriptionSubscriber):
                    return [value]
                if isinstance(value, Mapping):
                    return [dict(value)]
                if isinstance(value, Sequence) and not isinstance(
                    value, (str, bytes, bytearray)
                ):
                    normalized: list[Any] = []
                    for item in value:
                        if isinstance(item, MarketDataSubscriptionSubscriber):
                            normalized.append(item)
                        elif isinstance(item, Mapping):
                            normalized.append(dict(item))
                        else:
                            normalized.append(item)
                    return normalized
                if value is None:
                    return []
                return [value]

            subscriber_map: dict[str, list[Any]] = {}
            subscribers_value = data.get("subscribers")
            combined_subscribers: list[Any] = []

            if isinstance(subscribers_value, Mapping):
                for key, value in subscribers_value.items():
                    normalized_key = _normalize_stream_key(key) or key
                    normalized_collection = _normalize_subscriber_collection(value)
                    if normalized_key in {"dom", "ticker", "latest_price", "bars"}:
                        subscriber_map[normalized_key] = normalized_collection
                    else:
                        combined_subscribers.extend(normalized_collection)
                data["subscribers"] = combined_subscribers
            else:
                combined_subscribers = _normalize_subscriber_collection(
                    subscribers_value
                )
                data["subscribers"] = combined_subscribers

            dom_subscribers = _normalize_subscriber_collection(data.get("dom_subscribers"))
            ticker_subscribers = _normalize_subscriber_collection(
                data.get("ticker_subscribers")
            )
            latest_price_subscribers = _normalize_subscriber_collection(
                data.get("latest_price_subscribers")
            )
            bar_subscribers = _normalize_subscriber_collection(data.get("bar_subscribers"))

            def _filter_by_stream(items: Sequence[Any], stream: str) -> list[dict[str, Any]]:
                filtered: list[dict[str, Any]] = []
                for entry in items:
                    if isinstance(
                        entry,
                        (MarketDataSubscriptionSubscriber, MarketDataSubscriptionSubscriberView),
                    ):
                        source = entry.model_dump(mode="python", exclude_none=True)
                    elif isinstance(entry, Mapping):
                        source = entry
                    else:
                        continue
                    stream_value = source.get("stream")
                    normalized = _normalize_stream_key(stream_value)
                    if normalized is None and isinstance(stream_value, str):
                        token = stream_value.strip().lower()
                        if token.endswith(f".{stream}"):
                            normalized = stream
                    if normalized == stream:
                        filtered.append(dict(source))
                return filtered

            def _finalize_subscribers(
                items: Sequence[Any], default_stream: str | None
            ) -> list[dict[str, Any]]:
                finalized: list[dict[str, Any]] = []
                for entry in items:
                    if isinstance(entry, MarketDataSubscriptionSubscriber):
                        payload = entry.model_dump(mode="python", exclude_unset=True)
                    elif isinstance(entry, Mapping):
                        payload = dict(entry)
                    else:
                        continue

                    stream_value = payload.get("stream")
                    normalized_stream = _normalize_stream_key(stream_value)
                    if normalized_stream is None and isinstance(stream_value, str):
                        token = stream_value.strip().lower()
                        if token.endswith(".dom"):
                            normalized_stream = "dom"
                        elif token.endswith(".ticker"):
                            normalized_stream = "ticker"
                        elif token.endswith(".bars") or token.endswith(".bar"):
                            normalized_stream = "bars"
                    if normalized_stream:
                        payload["stream"] = normalized_stream
                    elif default_stream:
                        payload["stream"] = default_stream
                    elif "stream" in payload and payload["stream"] is None:
                        payload.pop("stream", None)

                    owner_value = payload.get("owner_id")
                    if isinstance(owner_value, str):
                        owner_token = owner_value.strip()
                        payload["owner_id"] = owner_token or owner_value
                    source_value = payload.get("source")
                    if isinstance(source_value, str):
                        source_token = source_value.strip()
                        payload["source"] = source_token or source_value

                    finalized.append(payload)
                return finalized

            if not dom_subscribers:
                dom_subscribers = subscriber_map.get("dom", [])
            if not ticker_subscribers:
                ticker_subscribers = subscriber_map.get("ticker", [])
            if not latest_price_subscribers:
                latest_price_subscribers = subscriber_map.get("latest_price", [])
            if not bar_subscribers:
                bar_subscribers = subscriber_map.get("bars", [])

            if not dom_subscribers and combined_subscribers:
                dom_subscribers = _filter_by_stream(combined_subscribers, "dom")
            if not ticker_subscribers and combined_subscribers:
                ticker_subscribers = _filter_by_stream(combined_subscribers, "ticker")
            if not latest_price_subscribers and combined_subscribers:
                latest_price_subscribers = _filter_by_stream(
                    combined_subscribers, "latest_price"
                )
            if not bar_subscribers and combined_subscribers:
                bar_subscribers = _filter_by_stream(combined_subscribers, "bars")

            dom_subscribers = _finalize_subscribers(dom_subscribers, "dom")
            ticker_subscribers = _finalize_subscribers(ticker_subscribers, "ticker")
            latest_price_subscribers = _finalize_subscribers(
                latest_price_subscribers, "latest_price"
            )
            bar_subscribers = _finalize_subscribers(bar_subscribers, "bars")

            if not combined_subscribers:
                combined_subscribers = (
                    list(dom_subscribers)
                    + list(ticker_subscribers)
                    + list(latest_price_subscribers)
                    + list(bar_subscribers)
                )
                data["subscribers"] = combined_subscribers
            else:
                data["subscribers"] = _finalize_subscribers(
                    combined_subscribers, default_stream=None
                )

            data["dom_subscribers"] = dom_subscribers
            data["ticker_subscribers"] = ticker_subscribers
            data["latest_price_subscribers"] = latest_price_subscribers
            data["bar_subscribers"] = bar_subscribers

            if not data.get("timeframe"):
                timeframe_candidate: str | None = None
                metadata_block = data.get("metadata")
                if isinstance(metadata_block, Mapping):
                    raw_timeframe = metadata_block.get("timeframe") or metadata_block.get(
                        "bar_timeframe"
                    )
                    if isinstance(raw_timeframe, str) and raw_timeframe.strip():
                        timeframe_candidate = raw_timeframe.strip()
                if timeframe_candidate is None:
                    streams_block = data.get("streams")
                    if isinstance(streams_block, Mapping):
                        bars_block = streams_block.get("bars")
                        if isinstance(bars_block, Mapping):
                            raw_timeframe = bars_block.get("timeframe") or bars_block.get(
                                "bar_timeframe"
                            )
                            if isinstance(raw_timeframe, str) and raw_timeframe.strip():
                                timeframe_candidate = raw_timeframe.strip()
                if timeframe_candidate is None:
                    for subscriber in bar_subscribers:
                        raw_timeframe = subscriber.get("timeframe")
                        if isinstance(raw_timeframe, str) and raw_timeframe.strip():
                            timeframe_candidate = raw_timeframe.strip()
                            break
                if timeframe_candidate is not None:
                    data["timeframe"] = timeframe_candidate

            symbol_state = data.get("symbol_state")
            state_mapping: Mapping[str, Any] | None = None
            if isinstance(symbol_state, MarketDataSymbolState):
                state_mapping = symbol_state.model_dump(mode="python", exclude_none=True)
            elif isinstance(symbol_state, Mapping):
                state_mapping = symbol_state
            if state_mapping is not None:
                if not data.get("symbol"):
                    symbol_value = state_mapping.get("symbol")
                    if isinstance(symbol_value, str) and symbol_value.strip():
                        data["symbol"] = symbol_value
                for field_name in ("sec_type", "exchange", "currency", "local_symbol"):
                    if data.get(field_name):
                        continue
                    candidate = state_mapping.get(field_name)
                    if isinstance(candidate, str) and candidate.strip():
                        data[field_name] = candidate

            obj = data
        return super().model_validate(obj, *args, **kwargs)


class MarketDataPriceResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    price: float | None = Field(None)


class MarketDataServiceError(RuntimeError):
    pass


@dataclass(slots=True)
class MarketDataServiceResponseError(MarketDataServiceError):
    status_code: int
    detail: str | None = None
    method: str | None = None
    path: str | None = None
    params: Mapping[str, Any] | None = None
    json: Mapping[str, Any] | None = None
    context: Mapping[str, Any] | None = None

    def __str__(self) -> str:
        message = self.detail or "Market data service returned an error"
        return f"{message} (status={self.status_code})"


class MarketDataServiceUnavailable(MarketDataServiceError):
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class MarketDataServiceClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url) or ""
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._subscription_cache: dict[str, dict[str, Any]] = {}
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._request_id_manager = ContextRequestIdManager()
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    def set_base_url(self, base_url: str | None) -> bool:
        normalized = self._normalize_base_url(base_url) or ""
        if normalized == self._base_url:
            return False

        self._base_url = normalized
        client = self._client
        client_loop = self._client_loop
        self._client = None
        self._client_loop = None

        if client is None:
            return True

        async def _close() -> None:
            with suppress(Exception):
                await client.aclose()

        if client_loop is not None and not client_loop.is_closed():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is client_loop:
                coro = _close()
                try:
                    running_loop.create_task(coro)
                except Exception:
                    try:
                        coro.close()
                    except Exception:
                        pass
            elif client_loop.is_running():
                try:
                    coro = _close()
                    future = asyncio.run_coroutine_threadsafe(coro, client_loop)
                    future.result(timeout=5.0)
                except FutureTimeoutError:
                    future.cancel()
                    LOGGER.debug("Timed out closing market data client on background loop")
                except Exception:
                    try:
                        coro.close()
                    except Exception:
                        pass
                    LOGGER.debug(
                        "Failed to close market data client on background loop",
                        exc_info=True,
                    )
            else:
                try:
                    asyncio.run(_close())
                except RuntimeError:
                    try:
                        running_loop = asyncio.get_running_loop()
                    except RuntimeError:
                        running_loop = None
                    if running_loop is not None:
                        coro = _close()
                        try:
                            running_loop.create_task(coro)
                        except Exception:
                            try:
                                coro.close()
                            except Exception:
                                pass
        else:
            try:
                asyncio.run(_close())
            except RuntimeError:
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is not None:
                    running_loop.create_task(_close())

        return True

    async def aclose(self) -> None:
        client = self._client
        if client is None:
            return

        client_loop = self._client_loop
        self._client = None
        self._client_loop = None

        async def _close() -> None:
            with suppress(Exception):
                await client.aclose()

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if client_loop is not None and not client_loop.is_closed():
            if running_loop is client_loop:
                try:
                    await _close()
                except Exception:
                    LOGGER.debug(
                        "Failed to close market data client on current loop",
                        exc_info=True,
                    )
            elif client_loop.is_running():
                try:
                    future = asyncio.run_coroutine_threadsafe(_close(), client_loop)
                    future.result(timeout=5.0)
                except FutureTimeoutError:
                    future.cancel()
                    LOGGER.debug("Timed out closing market data client on background loop")
                except Exception:
                    LOGGER.debug(
                        "Failed to close market data client on background loop",
                        exc_info=True,
                    )
            else:
                try:
                    await _close()
                except Exception:
                    LOGGER.debug("Fallback close failed", exc_info=True)
        else:
            try:
                await _close()
            except Exception:
                LOGGER.debug("Failed to close market data client", exc_info=True)

    async def fetch_verified_historical(self, *, symbol: str, timeframe: str,
                                        start: datetime, end: datetime) -> MarketDataRangeResponse:
        payload = await self._request("GET", "/market/historical/verified", params={
            "symbol": symbol, "timeframe": timeframe,
            "start": _ensure_utc(start).isoformat(), "end": _ensure_utc(end).isoformat()}, request_timeout=90.0)
        return MarketDataRangeResponse.model_validate(payload)

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        source: str | None = None,
        force_ib: bool | None = None,
        schedule_backfill: bool | None = None,
    ) -> MarketDataRangeResponse:
        params: dict[str, Any] = {"symbol": symbol}
        if timeframe:
            params["timeframe"] = timeframe
        if start:
            params["start"] = _ensure_utc(start).isoformat()
        if end:
            params["end"] = _ensure_utc(end).isoformat()
        source_value = source
        if source_value is None and force_ib:
            source_value = "ib"
        if source_value:
            params["source"] = source_value
        if schedule_backfill is not None:
            params["schedule_backfill"] = "true" if schedule_backfill else "false"

        payload = await self._request("GET", "/market/historical", params=params)
        try:
            return MarketDataRangeResponse.model_validate(payload)
        except ValidationError as exc:
            detail = "Invalid historical payload"
            try:
                first_error = exc.errors()[0]
                loc = ",".join(str(x) for x in first_error.get("loc", []))
                msg = first_error.get("msg", "validation error")
                detail = f"{detail}: {msg} at {loc}" if loc else f"{detail}: {msg}"
            except Exception:
                pass
            raise MarketDataServiceResponseError(400, detail)

    async def fetch_kline(
        self,
        *,
        symbol: str,
        interval_seconds: int,
        duration_seconds: int,
        timeframe: str | None = None,
        end: datetime | None = None,
    ) -> MarketDataKlineResponse:
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval_seconds": interval_seconds,
            "duration_seconds": duration_seconds,
        }
        if timeframe:
            params["timeframe"] = timeframe
        if end:
            params["end"] = _ensure_utc(end).isoformat()

        payload = await self._request("GET", "/market/kline", params=params)
        return MarketDataKlineResponse.model_validate(payload)

    async def fetch_availability(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        refresh: bool = False,
    ) -> MarketDataAvailability:
        params: dict[str, Any] = {"symbol": symbol}
        if timeframe:
            params["timeframe"] = timeframe
        if refresh:
            params["refresh"] = "true"

        payload = await self._request("GET", "/market/availability", params=params)
        return MarketDataAvailability.model_validate(payload)

    async def fetch_option_chain(
        self,
        *,
        symbol: str,
        sec_type: str = "STK",
        exchange: str | None = None,
        currency: str | None = None,
        target_dte_days: int = 7,
        min_dte_days: int = 3,
        max_dte_days: int = 14,
        strike_count: int = 3,
        include_quotes: bool = True,
        right: str | None = None,
    ) -> MarketDataOptionChainResponse:
        params: dict[str, Any] = {
            "symbol": symbol,
            "sec_type": sec_type,
            "target_dte_days": int(target_dte_days),
            "min_dte_days": int(min_dte_days),
            "max_dte_days": int(max_dte_days),
            "strike_count": int(strike_count),
            "include_quotes": "true" if include_quotes else "false",
        }
        if exchange:
            params["exchange"] = exchange
        if currency:
            params["currency"] = currency
        if right:
            params["right"] = right
        payload = await self._request("GET", "/market/options/chain", params=params)
        return MarketDataOptionChainResponse.model_validate(payload)

    async def fetch_option_snapshot(
        self,
        *,
        symbol: str,
        expiry: str,
        strike: float,
        right: str,
        exchange: str | None = None,
        currency: str | None = None,
        multiplier: str | None = None,
        trading_class: str | None = None,
    ) -> MarketDataOptionSnapshotResponse:
        params: dict[str, Any] = {
            "symbol": symbol,
            "expiry": expiry,
            "strike": strike,
            "right": right,
        }
        if exchange:
            params["exchange"] = exchange
        if currency:
            params["currency"] = currency
        if multiplier:
            params["multiplier"] = multiplier
        if trading_class:
            params["trading_class"] = trading_class
        payload = await self._request("GET", "/market/options/snapshot", params=params)
        return MarketDataOptionSnapshotResponse.model_validate(payload)

    async def get_scanner_parameters(self) -> str:
        payload = await self._request(
            "GET",
            "/market/scanner/parameters",
            expect_mapping=False,
        )
        if isinstance(payload, str):
            return payload
        if isinstance(payload, Mapping):
            for key in ("parameters", "raw", "metadata"):
                value = payload.get(key)
                if isinstance(value, str):
                    return value
        if payload is None:
            return ""
        return str(payload)

    async def run_scanner(
        self,
        subscription: Mapping[str, Any],
        filter_options: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        payload = {"subscription": subscription}
        if filter_options:
            payload["filter_options"] = filter_options
        result = await self._request(
            "POST", "/market/scanner/run", json=payload, expect_mapping=False
        )
        if isinstance(result, list):
            return result
        if isinstance(result, Mapping):
            items = result.get("items") or result.get("results")
            if isinstance(items, list):
                return items
        if result is None:
            return []
        raise MarketDataServiceResponseError(
            200,
            "Market data service returned an unexpected scanner payload",
        )

    async def start_subscription(
        self, payload: MarketDataSubscriptionStartRequest | Mapping[str, Any]
    ) -> MarketDataSubscriptionResponse:
        body = (
            payload.to_payload()
            if isinstance(payload, MarketDataSubscriptionStartRequest)
            else dict(payload)
        )
        response = await self._request(
            "POST",
            "/market/subscription/start",
            json=body,
            retry_attempts=2,
        )
        normalized = self._normalize_subscription_response(response, request=body)
        result = MarketDataSubscriptionResponse.model_validate(normalized)

        request_mapping = dict(body) if isinstance(body, Mapping) else {}
        symbol_key = self._select_first_non_empty(
            [result.symbol, request_mapping.get("symbol")]
        )

        if symbol_key:
            fallback_enable = {
                "enable_dom": request_mapping.get("enable_dom"),
                "enable_ticker": request_mapping.get("enable_ticker"),
                "enable_bars": request_mapping.get("enable_bars"),
            }
            fallback_symbol = request_mapping.get("symbol")
            fallback_sec_type = request_mapping.get("sec_type")
            entry = self._update_subscription_cache_entry(
                symbol_key,
                symbol=result.symbol,
                symbol_state=result.symbol_state,
                fallback_symbol=fallback_symbol,
                fallback_sec_type=fallback_sec_type,
                enable_dom=result.enable_dom,
                enable_ticker=result.enable_ticker,
                enable_bars=result.enable_bars,
                fallback_enable=fallback_enable,
                subscribers=result.subscribers,
                dom_subscribers=result.dom_subscribers,
                ticker_subscribers=result.ticker_subscribers,
                bar_subscribers=result.bar_subscribers,
                stop_allowed=result.stop_allowed,
            )
            entry.pop("streams", None)
            entry.pop("features", None)
            entry.pop("active_streams", None)
        return result

    async def healthz(self) -> Mapping[str, Any]:
        payload = await self._request("GET", "/healthz")
        return payload if isinstance(payload, Mapping) else {}

    async def stop_subscription(
        self,
        subscription: MarketDataSubscriptionStopRequest | str,
        *,
        owner_id: str | None = None,
        source: str | None = None,
        symbol: str | None = None,
        disable_streams: bool = True,
    ) -> MarketDataSubscriptionStopResponse:
        if isinstance(subscription, MarketDataSubscriptionStopRequest):
            request_model = subscription
            if owner_id is not None:
                if subscription.owner_id is not None and subscription.owner_id != owner_id:
                    raise ValueError(
                        "Conflicting owner_id provided for stop subscription request"
                    )
                if subscription.owner_id is None:
                    request_model = subscription.model_copy(
                        update={"owner_id": owner_id}
                    )
            if source is not None and subscription.source != source:
                raise ValueError(
                    "Conflicting source provided for stop subscription request"
                )
        else:
            effective_owner = owner_id
            if not effective_owner:
                raise ValueError(
                    "owner_id is required when stopping subscriptions by identifier"
                )
            effective_source = source or effective_owner
            effective_symbol = symbol
            if not effective_symbol:
                raise ValueError(
                    "symbol is required when stopping subscriptions by identifier"
                )
            payload: dict[str, Any] = {
                "subscription_id": subscription,
                "symbol": effective_symbol,
                "owner_id": effective_owner,
                "source": effective_source,
            }
            if disable_streams:
                payload.update(
                    enable_dom=False,
                    enable_ticker=False,
                    enable_bars=False,
                )
            request_model = MarketDataSubscriptionStopRequest(**payload)
        body = request_model.to_payload()
        response = await self._request(
            "POST",
            "/market/subscription/stop",
            json=body,
        )
        result = MarketDataSubscriptionStopResponse.model_validate(response)
        status_payload = result.subscription

        subscription_id = self._select_first_non_empty(
            [
                status_payload.subscription_id,
                request_model.subscription_id,
            ]
        )

        fallback_enable = {
            "enable_dom": request_model.enable_dom,
            "enable_ticker": request_model.enable_ticker,
            "enable_bars": request_model.enable_bars,
        }
        fallback_symbol = status_payload.symbol or request_model.symbol
        fallback_sec_type = request_model.sec_type

        def _apply(subscription_key: str) -> None:
            entry = self._update_subscription_cache_entry(
                subscription_key,
                symbol=status_payload.symbol,
                fallback_symbol=fallback_symbol,
                fallback_sec_type=fallback_sec_type,
                enable_dom=status_payload.enable_dom,
                enable_ticker=status_payload.enable_ticker,
                enable_bars=status_payload.enable_bars,
                fallback_enable=fallback_enable,
                subscribers=status_payload.subscribers,
                dom_subscribers=status_payload.dom_subscribers,
                ticker_subscribers=status_payload.ticker_subscribers,
                bar_subscribers=status_payload.bar_subscribers,
            )
            entry.pop("streams", None)
            entry.pop("features", None)
            entry.pop("active_streams", None)
            if not self._should_retain_subscription_entry(entry):
                self._subscription_cache.pop(subscription_key, None)

        if subscription_id:
            _apply(subscription_id)
        else:
            lookup_symbol = self._select_first_non_empty([fallback_symbol])
            if lookup_symbol:
                matching_keys = [
                    cache_key
                    for cache_key, entry in self._subscription_cache.items()
                    if self._select_first_non_empty([entry.get("symbol")]) == lookup_symbol
                ]
                for cache_key in matching_keys:
                    _apply(cache_key)
        return result

    async def sync_history_cache_targets(
        self,
        payload: MarketDataHistoryCacheSyncRequest | Mapping[str, Any],
    ) -> Mapping[str, Any]:
        body = (
            payload.to_payload()
            if isinstance(payload, MarketDataHistoryCacheSyncRequest)
            else dict(payload)
        )
        response = await self._request(
            "POST",
            "/market/history-cache/sync",
            json=body,
        )
        return response if isinstance(response, Mapping) else {"status": "accepted"}

    async def repair_history_cache_range(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """Schedule bounded original-provider repairs; never restart a stream."""
        response = await self._request("POST", "/market/history-cache/repair", json=dict(payload))
        if not isinstance(response, Mapping):
            raise MarketDataServiceResponseError(500, "Invalid history repair receipt")
        return response

    async def list_history_cache_status(self) -> list[Mapping[str, Any]]:
        response = await self._request(
            "GET",
            "/market/history-cache/status",
            expect_mapping=False,
        )
        if isinstance(response, Sequence) and not isinstance(response, (str, bytes, bytearray)):
            return [dict(item) for item in response if isinstance(item, Mapping)]
        raise MarketDataServiceResponseError(
            500, "Market data service returned an invalid history cache status list"
        )

    async def list_subscriptions(
        self,
        *,
        include_historical: bool = True,
        subscription_ids: Sequence[str] | None = None,
        symbols: Sequence[str] | None = None,
        streams: Sequence[str] | None = None,
        owner_ids: Sequence[str] | None = None,
        fields: Sequence[str] | None = None,
        cache_ttl_seconds: float | None = None,
    ) -> list[MarketDataSubscriptionConfig]:
        params: dict[str, Any] = {"include_historical": "true" if include_historical else "false"}
        for key, values in (
            ("subscription_id", subscription_ids),
            ("symbol", symbols),
            ("stream", streams),
            ("owner_id", owner_ids),
            ("fields", fields),
        ):
            tokens = [str(item).strip() for item in (values or []) if str(item).strip()]
            if tokens:
                params[key] = ",".join(tokens)
        if cache_ttl_seconds is not None and cache_ttl_seconds > 0:
            params["cache_ttl_seconds"] = str(float(cache_ttl_seconds))
        response = await self._request(
            "GET",
            "/market/subscription",
            params=params or None,
            expect_mapping=False,
        )
        if not isinstance(response, Sequence):
            raise MarketDataServiceResponseError(
                500, "Market data service returned an invalid subscription list"
            )
        configs = [
            MarketDataSubscriptionConfig.model_validate(item)
            for item in response
            if isinstance(item, Mapping)
        ]
        rebuilt_cache: dict[str, dict[str, Any]] = {}
        for config in configs:
            entry: dict[str, Any] = {}
            fallback_enable = {
                "enable_dom": config.enable_dom,
                "enable_ticker": config.enable_ticker,
                "enable_bars": config.enable_bars,
            }
            self._populate_subscription_entry(
                entry,
                symbol=config.symbol,
                sec_type=config.sec_type,
                symbol_state=config.symbol_state,
                fallback_symbol=config.symbol,
                fallback_sec_type=config.sec_type,
                enable_dom=config.enable_dom,
                enable_ticker=config.enable_ticker,
                enable_bars=config.enable_bars,
                fallback_enable=fallback_enable,
                subscribers=config.subscribers,
                dom_subscribers=config.dom_subscribers,
                ticker_subscribers=config.ticker_subscribers,
                bar_subscribers=config.bar_subscribers,
                stop_allowed=config.stop_allowed,
            )
            entry.pop("streams", None)
            entry.pop("features", None)
            entry.pop("active_streams", None)
            config_subscription_id = self._select_first_non_empty(
                [
                    getattr(config, "subscription_id", None),
                    getattr(config, "subscriptionId", None),
                    config.symbol,
                ]
            )
            rebuilt_cache[config_subscription_id or config.symbol] = entry
        self._subscription_cache = rebuilt_cache
        return configs

    async def resubscribe_all(self) -> dict[str, Any]:
        response = await self._request(
            "POST", "/market/subscription/resubscribe"
        )
        if not isinstance(response, Mapping):
            raise MarketDataServiceResponseError(
                500, "Market data service returned an invalid resubscribe response"
            )
        return dict(response)

    def _update_subscription_cache_entry(
        self,
        subscription_id: str,
        *,
        symbol: str | None = None,
        sec_type: str | None = None,
        symbol_state: MarketDataSymbolState | Mapping[str, Any] | None = None,
        fallback_symbol: str | None = None,
        fallback_sec_type: str | None = None,
        enable_dom: bool | None = None,
        enable_ticker: bool | None = None,
        enable_bars: bool | None = None,
        fallback_enable: Mapping[str, Any] | None = None,
        subscribers: Sequence[Any] | None = None,
        dom_subscribers: Sequence[Any] | None = None,
        ticker_subscribers: Sequence[Any] | None = None,
        bar_subscribers: Sequence[Any] | None = None,
        stop_allowed: bool | None = None,
    ) -> dict[str, Any]:
        entry = self._subscription_cache.setdefault(subscription_id, {})
        self._populate_subscription_entry(
            entry,
            symbol=symbol,
            sec_type=sec_type,
            symbol_state=symbol_state,
            fallback_symbol=fallback_symbol,
            fallback_sec_type=fallback_sec_type,
            enable_dom=enable_dom,
            enable_ticker=enable_ticker,
            enable_bars=enable_bars,
            fallback_enable=fallback_enable,
            subscribers=subscribers,
            dom_subscribers=dom_subscribers,
            ticker_subscribers=ticker_subscribers,
            bar_subscribers=bar_subscribers,
            stop_allowed=stop_allowed,
        )
        return entry

    def _populate_subscription_entry(
        self,
        entry: dict[str, Any],
        *,
        symbol: str | None = None,
        sec_type: str | None = None,
        symbol_state: MarketDataSymbolState | Mapping[str, Any] | None = None,
        fallback_symbol: str | None = None,
        fallback_sec_type: str | None = None,
        enable_dom: bool | None = None,
        enable_ticker: bool | None = None,
        enable_bars: bool | None = None,
        fallback_enable: Mapping[str, Any] | None = None,
        subscribers: Sequence[Any] | None = None,
        dom_subscribers: Sequence[Any] | None = None,
        ticker_subscribers: Sequence[Any] | None = None,
        bar_subscribers: Sequence[Any] | None = None,
        stop_allowed: bool | None = None,
    ) -> None:
        entry.pop("streams", None)
        entry.pop("features", None)
        entry.pop("active_streams", None)

        state_mapping = self._clone_symbol_state(symbol_state)
        if state_mapping is not None:
            entry["symbol_state"] = state_mapping

        symbol_candidate = self._select_first_non_empty(
            [
                symbol,
                state_mapping.get("symbol") if isinstance(state_mapping, Mapping) else None,
                fallback_symbol,
                entry.get("symbol"),
            ]
        )
        if symbol_candidate:
            entry["symbol"] = symbol_candidate

        sec_type_candidate = self._select_first_non_empty(
            [
                sec_type,
                state_mapping.get("sec_type") if isinstance(state_mapping, Mapping) else None,
                fallback_sec_type,
                entry.get("sec_type"),
            ]
        )
        if sec_type_candidate:
            entry["sec_type"] = sec_type_candidate

        fallback_enable = fallback_enable or {}

        def _apply_flag(name: str, value: bool | None) -> None:
            if isinstance(value, bool):
                entry[name] = value
                return
            fallback_value = fallback_enable.get(name)
            if isinstance(fallback_value, bool) and name not in entry:
                entry[name] = fallback_value

        _apply_flag("enable_dom", enable_dom)
        _apply_flag("enable_ticker", enable_ticker)
        _apply_flag("enable_bars", enable_bars)

        if subscribers is not None:
            entry["subscribers"] = self._clone_subscribers_collection(subscribers)
        elif "subscribers" not in entry:
            entry["subscribers"] = []

        if dom_subscribers is not None:
            entry["dom_subscribers"] = self._clone_subscribers_collection(dom_subscribers)
        elif "dom_subscribers" not in entry:
            entry["dom_subscribers"] = []

        if ticker_subscribers is not None:
            entry["ticker_subscribers"] = self._clone_subscribers_collection(
                ticker_subscribers
            )
        elif "ticker_subscribers" not in entry:
            entry["ticker_subscribers"] = []

        if bar_subscribers is not None:
            entry["bar_subscribers"] = self._clone_subscribers_collection(bar_subscribers)
        elif "bar_subscribers" not in entry:
            entry["bar_subscribers"] = []

        if isinstance(stop_allowed, bool):
            entry["stop_allowed"] = stop_allowed

    @staticmethod
    def _clone_subscribers_collection(
        collection: Sequence[Any] | None,
    ) -> list[dict[str, Any]]:
        if not collection:
            return []
        cloned: list[dict[str, Any]] = []
        for item in collection:
            if isinstance(
                item,
                (
                    MarketDataSubscriptionSubscriber,
                    MarketDataSubscriptionStatusSubscriber,
                    MarketDataSubscriptionSubscriberView,
                ),
            ):
                payload = item.model_dump(
                    mode="python",
                    exclude_none=True,
                    exclude_unset=True,
                    include={
                        "stream",
                        "owner_id",
                        "source",
                        "timeframe",
                        "name",
                        "subscribed_at",
                        "pushed_at",
                        "features",
                        "attachments",
                        "metadata",
                    },
                )
                try:
                    ref = getattr(item, "reference_count", None)
                except Exception:
                    ref = None
                if isinstance(ref, int):
                    payload["reference_count"] = ref
                cloned.append(payload)
            elif isinstance(item, Mapping):
                cloned.append({k: v for k, v in item.items()})
            else:
                cloned.append({"value": item})
        return cloned

    @staticmethod
    def _clone_symbol_state(
        state: MarketDataSymbolState | Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if isinstance(state, MarketDataSymbolState):
            return state.model_dump(mode="python", exclude_none=True, exclude_unset=True)
        if isinstance(state, Mapping):
            return {k: v for k, v in state.items()}
        return None

    @staticmethod
    def _select_first_non_empty(values: Sequence[Any] | Iterable[Any]) -> str | None:
        for value in values:
            if isinstance(value, str):
                candidate = value.strip()
                if candidate:
                    return candidate
        return None

    @staticmethod
    def _should_retain_subscription_entry(entry: Mapping[str, Any]) -> bool:
        for flag_name in ("enable_dom", "enable_ticker", "enable_bars"):
            if entry.get(flag_name) is True:
                return True
        for key in (
            "dom_subscribers",
            "ticker_subscribers",
            "bar_subscribers",
            "subscribers",
        ):
            value = entry.get(key)
            if isinstance(value, Sequence) and not isinstance(
                value, (str, bytes, bytearray)
            ):
                if value:
                    return True
        return False

    async def fetch_latest_bar(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
        subscription_id: str | None = None,
        timeframe: str | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
    ) -> MarketLatestBarResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        params: dict[str, Any] = {}
        if subscription_id is not None:
            params["subscription_id"] = normalized_identifier
        else:
            params["symbol"] = normalized_identifier
            if timeframe is not None:
                params["timeframe"] = str(timeframe).strip()
            if sec_type is not None:
                params["sec_type"] = str(sec_type).strip()
            if exchange is not None:
                params["exchange"] = str(exchange).strip()
            if currency is not None:
                params["currency"] = str(currency).strip()
            if local_symbol is not None:
                params["local_symbol"] = str(local_symbol).strip()
        # False must be explicit: downstream defaults may differ between
        # independently deployed service versions.
        params["force_refresh"] = "true" if force_refresh else "false"
        try:
            payload = await asyncio.wait_for(
                self._request("GET", "/market/bar/latest", params=params),
                timeout=_LATEST_BAR_REQUEST_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise MarketDataServiceUnavailable(
                "Latest bar request timed out; retry when market data is available",
                retryable=True,
            ) from exc
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="bar",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
        return MarketLatestBarResponse.model_validate(normalized)

    async def fetch_latest_dom(
        self,
        symbol: str,
        *,
        ensure_snapshot: bool = True,
        subscription_id: str | None = None,
    ) -> MarketLatestDOMResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        request_params: dict[str, Any] = {
            "ensure_snapshot": "true" if ensure_snapshot else "false",
        }
        if subscription_id is not None:
            request_params["subscription_id"] = normalized_identifier
        else:
            request_params["symbol"] = normalized_identifier
        try:
            payload = await self._request(
                "GET",
                "/market/dom/latest",
                params=request_params,
            )
        except MarketDataServiceResponseError as exc:
            if exc.status_code != 404:
                raise
            await self._maybe_refresh_base_url(force=True)
            payload = await self._request(
                "GET",
                "/market/dom/latest",
                params=request_params,
            )
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="dom",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
        return MarketLatestDOMResponse.model_validate(normalized)

    async def fetch_latest_ticker(
        self,
        symbol: str,
        *,
        subscription_id: str | None = None,
    ) -> MarketLatestTickerResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        params: dict[str, Any] = {}
        if subscription_id is not None:
            params["subscription_id"] = normalized_identifier
        else:
            params["symbol"] = normalized_identifier
        payload = await self._request(
            "GET",
            "/market/ticker/latest",
            params=params,
        )
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="ticker",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
        return MarketLatestTickerResponse.model_validate(normalized)

    async def fetch_latest_price(
        self,
        symbol: str,
        *,
        subscription_id: str | None = None,
        snapshot: bool = False,
        force_refresh: bool = False,
    ) -> MarketDataPriceResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        params: dict[str, Any] = {}
        if subscription_id is not None:
            params["subscription_id"] = normalized_identifier
        else:
            params["symbol"] = normalized_identifier
        params["snapshot"] = "true" if snapshot else "false"
        params["force_refresh"] = "true" if force_refresh else "false"
        payload = await self._request(
            "GET",
            "/market/price/latest",
            params=params,
        )
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="ticker",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol_value = normalized.get("symbol")
            if isinstance(symbol_value, str):
                cache["symbol"] = symbol_value
            sec_type_value = normalized.get("sec_type")
            if isinstance(sec_type_value, str):
                cache["sec_type"] = sec_type_value
        return MarketDataPriceResponse.model_validate(normalized)

    async def _ensure_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()

        client = self._client
        if client is not None:
            client_loop = self._client_loop
            recreate_client = False
            if client_loop is None:
                recreate_client = True
            else:
                if client_loop is not loop:
                    recreate_client = True
                elif client_loop.is_closed():
                    recreate_client = True
            if recreate_client:
                await self.aclose()

        if self._client is None:
            if not self._base_url:
                LOGGER.error("Market data client base URL is not configured")
                raise MarketDataServiceUnavailable(
                    "Market data client base URL is not configured",
                    retryable=False,
                )
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
            self._client_loop = loop
        return self._client

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str | None:
        if base_url is None:
            return None
        text = base_url.strip()
        if not text:
            return None
        normalized = text
        if "://" not in normalized:
            stripped = normalized.lstrip("/")
            if not stripped:
                return None
            normalized = f"http://{stripped}"
        parsed = urlsplit(normalized)
        path = parsed.path or ""
        if path.rstrip("/").lower() == "/api":
            parsed = parsed._replace(path="")
            normalized = urlunsplit(parsed)
        cleaned = normalized.rstrip("/") + "/"
        return cleaned

    async def _maybe_refresh_base_url(self, *, force: bool = False) -> None:
        resolver = self._base_url_resolver
        if resolver is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return
            try:
                resolved = await self._resolve_base_url(resolver, force=force)
            except Exception:
                LOGGER.exception("Market data base URL resolver failed")
                return
            normalized = self._normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                changed = self.set_base_url(normalized)
                if changed:
                    LOGGER.info("Market data client base URL updated to %s", normalized)

    async def _resolve_base_url(
        self,
        resolver: Callable[[], Awaitable[str | None]],
        *,
        force: bool = False,
    ) -> str | None:
        if force:
            owner = getattr(resolver, "__self__", None)
            refresh = getattr(owner, "refresh", None) if owner is not None else None
            if callable(refresh):
                try:
                    refreshed = await refresh(force=True)
                except TypeError:
                    refreshed = await refresh()
                if isinstance(refreshed, str):
                    return refreshed
                if refreshed is not None:
                    return str(refreshed)
                current = getattr(owner, "current", None)
                if callable(current):
                    existing = current()
                    if isinstance(existing, str):
                        return existing
                    if existing is not None:
                        return str(existing)
        return await resolver()

    def _normalize_snapshot_payload(
        self,
        payload: Any,
        subscription_id: str | None,
        *,
        kind: str,
        symbol_hint: str | None = None,
        sec_type_hint: str | None = None,
    ) -> Any:
        if not isinstance(payload, Mapping):
            return payload

        data = dict(payload)
        normalized_subscription_id: str | None = None
        if isinstance(subscription_id, str):
            normalized_subscription_id = subscription_id.strip() or None

        if kind != "historical" and normalized_subscription_id:
            data.setdefault("subscription_id", normalized_subscription_id)

        normalized_symbol_hint: str | None
        if isinstance(symbol_hint, str):
            normalized_symbol_hint = symbol_hint.strip() or None
        else:
            normalized_symbol_hint = None

        normalized_sec_type_hint: str | None
        if isinstance(sec_type_hint, str):
            normalized_sec_type_hint = sec_type_hint.strip() or None
        else:
            normalized_sec_type_hint = None

        symbol = data.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            fallback_symbol = (
                self._infer_symbol_from_subscription(normalized_subscription_id)
                if normalized_subscription_id
                else None
            )
            symbol = normalized_symbol_hint or fallback_symbol
            if symbol:
                data["symbol"] = symbol
        else:
            symbol = symbol.strip()
            if normalized_symbol_hint and symbol != normalized_symbol_hint:
                symbol = normalized_symbol_hint
                data["symbol"] = symbol

        sec_type = data.get("sec_type")
        if not isinstance(sec_type, str) or not sec_type.strip():
            if normalized_sec_type_hint:
                data["sec_type"] = normalized_sec_type_hint
            sec_type = normalized_sec_type_hint
        else:
            sec_type = sec_type.strip()
            if normalized_sec_type_hint and sec_type != normalized_sec_type_hint:
                sec_type = normalized_sec_type_hint
                data["sec_type"] = sec_type

        metadata_obj = data.get("metadata")
        if isinstance(metadata_obj, Mapping):
            metadata: dict[str, Any] = dict(metadata_obj)
        else:
            metadata = {}
        metadata.pop("price_scale", None)
        metadata.pop("price_scale_source", None)
        if metadata:
            data["metadata"] = metadata
        elif "metadata" in data:
            data.pop("metadata")

        data.pop("price_scale", None)
        data.pop("price_scale_source", None)
        data.pop("legacy_price_payload", None)

        return data

    def _normalize_symbol_state(
        self,
        payload: Any,
        *,
        subscription_id: str | None,
        symbol_hint: str | None,
        sec_type_hint: str | None,
        request_mapping: Mapping[str, Any],
        latest_payloads: Sequence[Mapping[str, Any]] | None,
    ) -> dict[str, Any] | None:
        state: dict[str, Any]
        if isinstance(payload, MarketDataSymbolState):
            state = payload.model_dump()
        elif isinstance(payload, Mapping):
            state = dict(payload)
        else:
            state = {}

        def _clean(value: Any) -> str | None:
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
            return None

        symbol_candidates: list[str] = []
        existing_symbol = _clean(state.get("symbol"))
        if existing_symbol:
            symbol_candidates.append(existing_symbol)
        hint_symbol = _clean(symbol_hint)
        if hint_symbol:
            symbol_candidates.append(hint_symbol)
        request_symbol = _clean(request_mapping.get("symbol"))
        if request_symbol:
            symbol_candidates.append(request_symbol)

        if latest_payloads:
            for payload_entry in latest_payloads:
                if not isinstance(payload_entry, Mapping):
                    continue
                candidate = _clean(payload_entry.get("symbol"))
                if candidate:
                    symbol_candidates.append(candidate)

        if subscription_id:
            inferred_symbol = self._infer_symbol_from_subscription(subscription_id)
            if inferred_symbol:
                symbol_candidates.append(inferred_symbol)

        symbol_value = next((item for item in symbol_candidates if item), None)
        if symbol_value:
            state["symbol"] = symbol_value

        sec_type_candidates: list[str] = []
        existing_sec_type = _clean(state.get("sec_type"))
        if existing_sec_type:
            sec_type_candidates.append(existing_sec_type)
        hint_sec_type = _clean(sec_type_hint)
        if hint_sec_type:
            sec_type_candidates.append(hint_sec_type)
        request_sec_type = _clean(request_mapping.get("sec_type"))
        if request_sec_type:
            sec_type_candidates.append(request_sec_type)
        if latest_payloads:
            for payload_entry in latest_payloads:
                if not isinstance(payload_entry, Mapping):
                    continue
                candidate = _clean(payload_entry.get("sec_type"))
                if candidate:
                    sec_type_candidates.append(candidate)

        sec_type_value = next((item for item in sec_type_candidates if item), None)
        if sec_type_value:
            state["sec_type"] = sec_type_value

        for key in ("exchange", "currency", "local_symbol"):
            if _clean(state.get(key)):
                continue
            hint = _clean(request_mapping.get(key))
            if hint:
                state[key] = hint

        simplified = _clean(state.get("simplified"))
        if not simplified and symbol_value:
            simplified_symbol = self._simplify_identifier(symbol_value)
            if simplified_symbol:
                state["simplified"] = simplified_symbol

        state.pop("subscription_id", None)

        return state or None

    @staticmethod
    def _normalize_stream_key(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        token = value.strip().lower()
        if not token:
            return None
        mapping = {
            "latest_price": "latest_price",
            "latest-price": "latest_price",
            "market.price.latest": "latest_price",
            "market_price_latest": "latest_price",
            "latest_ticker": "ticker",
            "ticker": "ticker",
            "tickers": "ticker",
            "market.ticker": "ticker",
            "market_ticker": "ticker",
            "latest_dom": "dom",
            "dom": "dom",
            "orderbook": "dom",
            "market.dom": "dom",
            "market_dom": "dom",
            "book": "dom",
            "latest_bar": "bars",
            "bar": "bars",
            "bars": "bars",
            "market.bar": "bars",
            "market.bars": "bars",
            "historical": "historical",
            "historical_bars": "historical",
            "history": "historical",
        }
        return mapping.get(token, token)

    @staticmethod
    def _serialize_subscribers(value: Any) -> tuple[list[Any], set[str]]:
        if isinstance(value, MarketDataSubscriptionSubscriber):
            serialized = value.model_dump()
            stream = serialized.get("stream")
            streams = {stream} if isinstance(stream, str) and stream else set()
            return [serialized], streams

        if isinstance(value, Mapping):
            flattened: list[Any] = []
            for _, entries in value.items():
                if isinstance(entries, Sequence) and not isinstance(
                    entries, (str, bytes, bytearray)
                ):
                    flattened.extend(entries)
                elif entries is not None:
                    flattened.append(entries)
            iterable = flattened
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            iterable = value
        elif value is None:
            return [], set()
        else:
            iterable = [value]

        serialized: list[Any] = []
        streams: set[str] = set()
        for item in iterable:
            if item is None:
                continue
            payload: Mapping[str, Any] | None = None
            if hasattr(item, "model_dump"):
                try:
                    raw_dump = item.model_dump()
                except Exception:
                    raw_dump = None
                if isinstance(raw_dump, Mapping):
                    payload = dict(raw_dump)
            if payload is None and isinstance(item, Mapping):
                payload = dict(item)

            if payload is not None:
                stream_name = payload.get("stream")
                if isinstance(stream_name, str) and stream_name:
                    streams.add(stream_name)
                serialized.append(payload)
            else:
                serialized.append(item)

        return serialized, streams

    def _normalize_subscribers(self, value: Any) -> list[dict[str, Any]]:
        serialized, _ = self._serialize_subscribers(value)
        normalized: list[dict[str, Any]] = []
        for item in serialized:
            if isinstance(item, Mapping):
                normalized.append(dict(item))
            elif hasattr(item, "model_dump"):
                try:
                    raw_dump = item.model_dump()
                except Exception:
                    normalized.append({"value": item})
                else:
                    if isinstance(raw_dump, Mapping):
                        normalized.append(dict(raw_dump))
                    else:
                        normalized.append({"value": raw_dump})
            else:
                normalized.append({"value": item})
        return normalized

    @staticmethod
    def _interpret_feature_flag(value: Any) -> bool | None:
        if isinstance(value, Mapping):
            for key in ("enabled", "active"):
                flag = value.get(key)
                if isinstance(flag, bool):
                    return flag
        elif isinstance(value, bool):
            return value
        return None

    @staticmethod
    def _is_stream_marked_active(entry: Any) -> bool | None:
        if not isinstance(entry, Mapping):
            return None

        for key in ("active", "enabled", "subscribed"):
            flag = entry.get(key)
            if isinstance(flag, bool):
                return flag

        status = entry.get("status")
        if isinstance(status, Mapping):
            for key in ("active", "enabled"):
                flag = status.get(key)
                if isinstance(flag, bool):
                    return flag
            state = status.get("state")
            if isinstance(state, str):
                normalized_state = state.strip().lower()
                if normalized_state in {"active", "enabled", "running"}:
                    return True
                if normalized_state in {"inactive", "disabled", "stopped"}:
                    return False

        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            for key in ("active", "enabled"):
                flag = metadata.get(key)
                if isinstance(flag, bool):
                    return flag

        subscribers = entry.get("subscribers")
        if isinstance(subscribers, Sequence) and not isinstance(
            subscribers, (str, bytes, bytearray)
        ):
            return len(subscribers) > 0

        return None

    @staticmethod
    def _derive_active_streams(
        streams_payload: Mapping[str, Any] | None,
        *,
        subscriber_streams: Iterable[str] | None = None,
        feature_payload: Mapping[str, Any] | None = None,
    ) -> set[str]:
        active: set[str] = set()
        if subscriber_streams:
            for stream_name in subscriber_streams:
                if isinstance(stream_name, str) and stream_name:
                    active.add(stream_name)

        if isinstance(streams_payload, Mapping):
            for stream_name, entry in streams_payload.items():
                flag = MarketDataServiceClient._is_stream_marked_active(entry)
                if flag is True and isinstance(stream_name, str) and stream_name:
                    active.add(stream_name)
                elif flag is False and stream_name in active:
                    active.discard(stream_name)

        if isinstance(feature_payload, Mapping):
            for stream_name, value in feature_payload.items():
                if not isinstance(stream_name, str) or not stream_name:
                    continue
                flag = MarketDataServiceClient._interpret_feature_flag(value)
                if flag is True:
                    active.add(stream_name)
                elif flag is False and stream_name in active:
                    active.discard(stream_name)

        return {name for name in active if isinstance(name, str) and name}

    def _normalize_streams_payload(
        self,
        payload: Any,
        *,
        subscription_id: str | None,
        symbol_hint: str | None,
        sec_type_hint: str | None,
    ) -> dict[str, Any]:
        if payload is None:
            return {}

        streams: dict[str, Any] = {}

        if isinstance(payload, Mapping):
            entries = list(payload.items())
        elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
            entries = []
            for entry in payload:
                if not isinstance(entry, Mapping):
                    continue
                stream_identifier = (
                    entry.get("stream")
                    or entry.get("stream_id")
                    or entry.get("stream_key")
                    or entry.get("stream_type")
                    or entry.get("id")
                    or entry.get("name")
                )
                normalized_key = self._normalize_stream_key(stream_identifier)
                if not normalized_key:
                    continue
                entries.append((normalized_key, entry))
        else:
            normalized = self._normalize_stream_entry(
                "ticker",
                payload,
                subscription_id=subscription_id,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            return {"ticker": normalized} if normalized else {}

        for key, value in entries:
            normalized_key = self._normalize_stream_key(key) or key
            normalized_entry = self._normalize_stream_entry(
                normalized_key,
                value,
                subscription_id=subscription_id,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            if normalized_entry is not None:
                streams[normalized_key] = normalized_entry

        return streams

    def _normalize_stream_entry(
        self,
        stream_key: str,
        entry: Any,
        *,
        subscription_id: str | None,
        symbol_hint: str | None,
        sec_type_hint: str | None,
    ) -> dict[str, Any] | None:
        payload_kind = "bar" if stream_key == "bars" else stream_key

        if isinstance(entry, Mapping):
            data = deepcopy(dict(entry))
        else:
            normalized_payload = self._normalize_snapshot_payload(
                entry,
                subscription_id,
                kind="historical" if stream_key == "historical" else payload_kind,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            if isinstance(normalized_payload, Mapping):
                entry_payload: Any = dict(normalized_payload)
            else:
                entry_payload = normalized_payload
            result: dict[str, Any] = {"stream": stream_key}
            if entry_payload is not None:
                if stream_key == "historical" and isinstance(
                    entry_payload, Sequence
                ) and not isinstance(entry_payload, (str, bytes, bytearray)):
                    bars: list[Any] = []
                    for item in entry_payload:
                        normalized_bar = self._normalize_snapshot_payload(
                            item,
                            subscription_id,
                            kind="historical",
                            symbol_hint=symbol_hint,
                            sec_type_hint=sec_type_hint,
                        )
                        if isinstance(normalized_bar, Mapping):
                            cleaned_bar = dict(normalized_bar)
                            cleaned_bar.pop("subscription_id", None)
                            bars.append(cleaned_bar)
                        elif normalized_bar is not None:
                            bars.append(normalized_bar)
                    result["bars"] = bars
                else:
                    result["payload"] = entry_payload
            return result

        stream_value = data.get("stream")
        if isinstance(stream_value, str):
            normalized_stream = self._normalize_stream_key(stream_value)
            if normalized_stream:
                data["stream"] = normalized_stream
            else:
                stripped = stream_value.strip()
                data["stream"] = stripped or stream_value
        else:
            data["stream"] = stream_key

        payload_value = data.get("payload", _SENTINEL)
        bars_value = data.get("bars", _SENTINEL)

        if stream_key == "historical":
            bars_source: Any = _SENTINEL
            if payload_value is not _SENTINEL and isinstance(
                payload_value, Sequence
            ) and not isinstance(payload_value, (str, bytes, bytearray)):
                bars_source = payload_value
            elif bars_value is not _SENTINEL:
                bars_source = bars_value

            if bars_source is not _SENTINEL:
                bars: list[Any] = []
                if isinstance(bars_source, Sequence) and not isinstance(
                    bars_source, (str, bytes, bytearray)
                ):
                    for item in bars_source:
                        normalized_bar = self._normalize_snapshot_payload(
                            item,
                            subscription_id,
                            kind="historical",
                            symbol_hint=symbol_hint,
                            sec_type_hint=sec_type_hint,
                        )
                        if isinstance(normalized_bar, Mapping):
                            cleaned_bar = dict(normalized_bar)
                            cleaned_bar.pop("subscription_id", None)
                            bars.append(cleaned_bar)
                        elif normalized_bar is not None:
                            bars.append(normalized_bar)
                elif bars_source is not None:
                    normalized_bar = self._normalize_snapshot_payload(
                        bars_source,
                        subscription_id,
                        kind="historical",
                        symbol_hint=symbol_hint,
                        sec_type_hint=sec_type_hint,
                    )
                    if isinstance(normalized_bar, Mapping):
                        cleaned_bar = dict(normalized_bar)
                        cleaned_bar.pop("subscription_id", None)
                        bars.append(cleaned_bar)
                    elif normalized_bar is not None:
                        bars.append(normalized_bar)
                data["bars"] = bars
            if payload_value is not _SENTINEL and not isinstance(
                payload_value, Sequence
            ):
                normalized_payload = self._normalize_snapshot_payload(
                    payload_value,
                    subscription_id,
                    kind="historical",
                    symbol_hint=symbol_hint,
                    sec_type_hint=sec_type_hint,
                )
                if isinstance(normalized_payload, Mapping):
                    data["payload"] = dict(normalized_payload)
                elif normalized_payload is not None:
                    data["payload"] = normalized_payload
                else:
                    data.pop("payload", None)
            else:
                data.pop("payload", None)
        elif payload_value is not _SENTINEL:
            normalized_payload = self._normalize_snapshot_payload(
                payload_value,
                subscription_id,
                kind=payload_kind,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            if isinstance(normalized_payload, Mapping):
                data["payload"] = dict(normalized_payload)
            elif normalized_payload is not None:
                data["payload"] = normalized_payload
            else:
                data.pop("payload", None)
        else:
            data.pop("payload", None)

        subscribers_value = data.get("subscribers")
        if isinstance(subscribers_value, Sequence) and not isinstance(
            subscribers_value, (str, bytes, bytearray)
        ):
            normalized_subscribers: list[Any] = []
            for subscriber in subscribers_value:
                if isinstance(subscriber, Mapping):
                    subscriber_data = dict(subscriber)
                    metadata = subscriber_data.get("metadata")
                    metadata_payload = (
                        dict(metadata) if isinstance(metadata, Mapping) else {}
                    )
                    if symbol_hint:
                        metadata_payload["symbol"] = symbol_hint
                    if sec_type_hint:
                        metadata_payload["sec_type"] = sec_type_hint
                    subscriber_data["metadata"] = metadata_payload
                    normalized_subscribers.append(subscriber_data)
                else:
                    normalized_subscribers.append(subscriber)
            data["subscribers"] = normalized_subscribers

        data.pop("stream_key", None)
        data.pop("stream_type", None)

        return data

    @staticmethod
    def _extract_metadata_value(payload: Mapping[str, Any], *keys: str) -> str | None:
        metadata = payload.get("metadata") if isinstance(payload, Mapping) else None
        if not isinstance(metadata, Mapping):
            return None
        for key in keys:
            value = metadata.get(key)
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
        return None

    @staticmethod
    def _simplify_identifier(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        simplified = re.sub(r"\s+", "", value).upper()
        return simplified or None

    @staticmethod
    def _infer_symbol_from_subscription(subscription_id: str) -> str | None:
        token = subscription_id.strip()
        if not token:
            return None
        if "|" in token:
            token = token.split("|", 1)[0].strip()
        return token.upper()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        expect_mapping: bool = True,
        retry_attempts: int | None = None,
        request_timeout: float | httpx.Timeout | None = None,
    ) -> Any:
        def _error_detail(exc: BaseException) -> str:
            text = str(exc).strip()
            if text:
                return text
            return exc.__class__.__name__

        await self._maybe_refresh_base_url(force=False)
        # Strategy Spec bounds subscription snapshots to three seconds. The old
        # eight-second readiness preflight guaranteed that the real endpoint was
        # cancelled first whenever health was degraded but traffic was usable.
        if not self._base_url:
            await self._wait_until_ready()
        request_headers = self._build_request_headers()
        timeout_options = {"timeout": request_timeout} if request_timeout is not None else {}
        target_path = path.strip()
        if target_path.startswith("/"):
            target_path = target_path.lstrip("/")
        normalized_method = method.upper().strip()
        if retry_attempts is not None:
            effective_retries = max(0, int(retry_attempts))
        elif normalized_method in {"GET", "HEAD", "OPTIONS"}:
            effective_retries = 1
        elif normalized_method == "POST" and target_path.startswith("/market/subscription/start"):
            effective_retries = 2
        else:
            effective_retries = 0
        attempt = 0
        while True:
            client = await self._ensure_client()
            try:
                response = await client.request(
                    method,
                    target_path,
                    params=params,
                    json=json,
                    headers=request_headers or None,
                    **timeout_options,
                )
            except RuntimeError as exc:
                text = str(exc)
                try:
                    await self.aclose()
                    await self._maybe_refresh_base_url(force=True)
                except Exception:
                    pass
                if "Event loop is closed" in text:
                    await asyncio.sleep(0.05)
                    client = await self._ensure_client()
                    try:
                        response = await client.request(
                            method,
                            target_path,
                            params=params,
                            json=json,
                            headers=request_headers or None,
                    **timeout_options,
                        )
                    except Exception:
                        try:
                            self.set_base_url(self._base_url or None)
                        except Exception:
                            pass
                        await asyncio.sleep(0.05)
                        client = await self._ensure_client()
                        try:
                            response = await client.request(
                                method,
                                target_path,
                                params=params,
                                json=json,
                                headers=request_headers or None,
                    **timeout_options,
                            )
                        except Exception:
                            raise MarketDataServiceUnavailable("Event loop is closed", retryable=True)
                else:
                    LOGGER.warning(
                        "Market data runtime request failure for %s %s [base_url=%s]: %s",
                        method.upper(),
                        path,
                        self._base_url or "<empty>",
                        _error_detail(exc),
                    )
                    raise MarketDataServiceUnavailable(
                        f"Market data service request failed: {_error_detail(exc)}",
                        retryable=True,
                    ) from exc
                break
            except httpx.TimeoutException as exc:
                if attempt < effective_retries:
                    LOGGER.info(
                        "Market data request timed out for %s %s [base_url=%s], retrying attempt=%s: %s",
                        method.upper(),
                        path,
                        self._base_url or "<empty>",
                        attempt + 1,
                        _error_detail(exc),
                    )
                    attempt += 1
                    await asyncio.sleep(min(0.5, 0.1 * attempt))
                    await self._maybe_refresh_base_url(force=True)
                    continue
                LOGGER.warning(
                    "Market data request timed out for %s %s [base_url=%s]: %s",
                    method.upper(),
                    path,
                    self._base_url or "<empty>",
                    _error_detail(exc),
                )
                raise MarketDataServiceUnavailable(
                    (
                        "Market data request "
                        f"{normalized_method} /{target_path} timed out "
                        f"(the service may still be healthy): {_error_detail(exc)}"
                    ),
                    retryable=True,
                ) from exc
            except httpx.InvalidURL as exc:
                LOGGER.error(
                    "Market data request failed due to invalid URL for %s %s: %s",
                    method.upper(),
                    path,
                    exc,
                )
                raise MarketDataServiceUnavailable(
                    f"Market data service request failed due to invalid URL: {exc}",
                    retryable=False,
                ) from exc
            except httpx.RequestError as exc:
                retryable = isinstance(
                    exc,
                    (
                        httpx.ConnectError,
                        httpx.RemoteProtocolError,
                        httpx.NetworkError,
                        httpx.TransportError,
                    ),
                )
                log = LOGGER.warning if retryable else LOGGER.error
                if retryable and attempt < effective_retries:
                    LOGGER.info(
                        "Market data transient request error for %s %s [base_url=%s] attempt=%s: %s",
                        method.upper(),
                        path,
                        self._base_url or "<empty>",
                        attempt + 1,
                        _error_detail(exc),
                    )
                    attempt += 1
                    await asyncio.sleep(min(0.5, 0.1 * attempt))
                    await self._maybe_refresh_base_url(force=True)
                    continue
                log(
                    "Market data request error for %s %s [base_url=%s]: %s",
                    method.upper(),
                    path,
                    self._base_url or "<empty>",
                    _error_detail(exc),
                )
                raise MarketDataServiceUnavailable(
                    f"Market data service request failed: {_error_detail(exc)}",
                    retryable=retryable,
                ) from exc
            break

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            cleaned_params = self._clean_request_metadata(params)
            cleaned_json = self._clean_request_metadata(json)
            context: dict[str, Any] | None = None
            subscription_id = None
            if isinstance(json, Mapping):
                raw_subscription = json.get("subscription_id")
                if isinstance(raw_subscription, str) and raw_subscription.strip():
                    subscription_id = raw_subscription.strip()
            if subscription_id:
                hints = self._subscription_cache.get(subscription_id, {})
                context = {"subscription_id": subscription_id}
                symbol_hint = hints.get("symbol")
                if isinstance(symbol_hint, str):
                    context["symbol"] = symbol_hint
                sec_type_hint = hints.get("sec_type")
                if isinstance(sec_type_hint, str):
                    context["sec_type"] = sec_type_hint
            raise MarketDataServiceResponseError(
                response.status_code,
                detail,
                method=method.upper(),
                path=path,
                params=cleaned_params,
                json=cleaned_json,
                context=context,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise MarketDataServiceResponseError(
                response.status_code,
                "Market data service returned invalid JSON",
            ) from exc

        if expect_mapping and not isinstance(data, Mapping):
            raise MarketDataServiceResponseError(
                response.status_code,
                "Market data service returned an unexpected payload",
            )

        return data

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(ready_until=self._ready_until,
            refresh_base_url=lambda:self._maybe_refresh_base_url(force=True),probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda:MarketDataServiceUnavailable('Market data service is not ready'))

    async def _probe_ready(self) -> bool:
        if not self._base_url:
            return False
        timeout_value = self._readiness_timeout
        timeout = httpx.Timeout(
            connect=timeout_value,
            read=timeout_value,
            write=timeout_value,
            pool=timeout_value,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=timeout,
                transport=self._transport,
            ) as probe:
                response = await probe.get("healthz")
        except Exception:
            return False
        if response.status_code >= 400:
            return False
        try:
            payload = response.json()
        except ValueError:
            return True
        if not isinstance(payload, Mapping):
            return True
        status = str(payload.get("status") or "").strip().lower()
        if not status:
            return True
        if status in {"ok", "ready", "healthy", "up", "degraded", "online"}:
            return True
        if status in {"down", "error", "unavailable", "failed", "critical"}:
            return False
        return True

    def _build_request_headers(self) -> dict[str, str]:
        request_id = self._request_id_manager.get_request_id()
        if not request_id:
            return {}
        token = str(request_id).strip()
        if not token:
            return {}
        return {
            "X-Request-ID": token,
            "X-Correlation-ID": token,
        }

    @staticmethod
    def _clean_request_metadata(
        payload: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not payload:
            return None
        cleaned: dict[str, Any] = {}
        for key, value in payload.items():
            if value is None:
                continue
            if isinstance(value, (str, int, float, bool)):
                cleaned[key] = value
            elif isinstance(value, (list, tuple)):
                filtered = [
                    item
                    for item in value
                    if isinstance(item, (str, int, float, bool)) or item is None
                ]
                if filtered:
                    cleaned[key] = filtered
            else:
                cleaned[key] = str(value)
        return cleaned or None

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None

        def _compose(detail_obj: Mapping[str, Any]) -> str | None:
            base = detail_obj.get("message")
            base_text = base if isinstance(base, str) and base.strip() else None
            reason = detail_obj.get("reason")
            hint = detail_obj.get("hint")
            extras: list[str] = []
            if isinstance(reason, str) and reason.strip():
                extras.append(f"reason={reason.strip()}")
            if hint is not None:
                hint_text = hint if isinstance(hint, str) else str(hint)
                hint_text = hint_text.strip() if isinstance(hint_text, str) else hint_text
                if hint_text:
                    extras.append(f"hint={hint_text}")
            if base_text and extras:
                return f"{base_text} ({'; '.join(extras)})"
            if base_text:
                return base_text
            if extras:
                return "; ".join(extras)
            return None

        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
            if isinstance(detail, Mapping):
                composed = _compose(detail)
                if composed:
                    return composed
            composed = _compose(payload)
            if composed:
                return composed
            return response.text or None

        return response.text or None

    def _normalize_subscription_response(
        self,
        payload: Any,
        *,
        request: Mapping[str, Any] | None = None,
    ) -> Any:
        if not isinstance(payload, Mapping):
            return payload

        data = dict(payload)
        subscription_block = data.get("subscription")
        if isinstance(subscription_block, Mapping):
            merged = dict(subscription_block)
            identifier = merged.get("subscription_id") or merged.get("id")
            if (
                isinstance(identifier, str)
                and identifier.strip()
                and "subscription_id" not in data
            ):
                data["subscription_id"] = identifier
            for key in (
                "subscription_id",
                "symbol",
                "sec_type",
                "exchange",
                "currency",
                "local_symbol",
                "symbol_state",
                "symbol_metadata",
                "stop_allowed",
            ):
                if key not in data and key in merged:
                    data[key] = merged[key]

            if "status" not in data and "status" in merged:
                data["status"] = merged["status"]

            block_streams = merged.get("streams")
            if block_streams is not None and "streams" not in data:
                data["streams"] = block_streams
            elif "streams" not in data:
                legacy_snapshots = merged.get("snapshots")
                if legacy_snapshots is not None:
                    data["streams"] = legacy_snapshots

            block_subscribers = merged.get("subscribers")
            if block_subscribers is not None and "subscribers" not in data:
                data["subscribers"] = block_subscribers

            for key in ("dom_subscribers", "ticker_subscribers", "bar_subscribers"):
                if key not in data and key in merged:
                    data[key] = merged[key]

            block_features = merged.get("features")
            if isinstance(block_features, Mapping):
                data["features"] = deepcopy(block_features)

            block_enable = merged.get("enable")
            if isinstance(block_enable, Mapping) and "enable" not in data:
                data["enable"] = dict(block_enable)
            for key, field_name in (
                ("enable_dom", "enable_dom"),
                ("enable_ticker", "enable_ticker"),
                ("enable_bars", "enable_bars"),
            ):
                if field_name in data:
                    continue
                toggle_value = merged.get(key)
                if isinstance(toggle_value, bool):
                    data[field_name] = toggle_value

            data.pop("subscription", None)

        request_mapping = dict(request) if isinstance(request, Mapping) else {}
        subscription_id = data.get("subscription_id")
        if not isinstance(subscription_id, str) or not subscription_id.strip():
            subscription_id = request_mapping.get("subscription_id")
        symbol_hint = request_mapping.get("symbol")
        sec_type_hint = request_mapping.get("sec_type")

        if isinstance(symbol_hint, str) and symbol_hint.strip():
            data.setdefault("symbol", symbol_hint.strip())
        if isinstance(sec_type_hint, str) and sec_type_hint.strip():
            data.setdefault("sec_type", sec_type_hint.strip())

        normalized_subscription_id: str | None = None
        if isinstance(subscription_id, str):
            normalized_subscription_id = subscription_id.strip() or None

        enable_block = data.get("enable")
        if isinstance(enable_block, Mapping):
            for key, field_name in (
                ("dom", "enable_dom"),
                ("ticker", "enable_ticker"),
                ("bars", "enable_bars"),
            ):
                if field_name in data:
                    continue
                toggle = enable_block.get(key)
                if isinstance(toggle, bool):
                    data[field_name] = toggle
                elif toggle is not None:
                    data[field_name] = bool(toggle)

        stream_payload = data.get("streams")
        legacy_payload = data.pop("snapshots", None)
        if stream_payload is None and legacy_payload is not None:
            stream_payload = legacy_payload

        streams = self._normalize_streams_payload(
            stream_payload,
            subscription_id=normalized_subscription_id,
            symbol_hint=symbol_hint,
            sec_type_hint=sec_type_hint,
        )
        if streams:
            data["streams"] = streams
        elif stream_payload is not None:
            data["streams"] = {}
        else:
            data.pop("streams", None)
        data.pop("snapshot", None)

        latest_payloads: list[Any] = []
        for entry_key, entry_value in streams.items():
            if not isinstance(entry_value, Mapping):
                continue
            if entry_key in {"ticker", "bars", "dom"}:
                payload_obj = entry_value.get("payload")
                if isinstance(payload_obj, Mapping):
                    latest_payloads.append(payload_obj)

        symbol_state = self._normalize_symbol_state(
            data.get("symbol_state") or data.get("symbol_metadata"),
            subscription_id=normalized_subscription_id,
            symbol_hint=symbol_hint,
            sec_type_hint=sec_type_hint,
            request_mapping=request_mapping,
            latest_payloads=latest_payloads,
        )
        if symbol_state:
            data["symbol_state"] = symbol_state

        raw_subscribers = data.pop("subscribers", None)
        normalized_subscribers = self._normalize_subscribers(raw_subscribers)
        if normalized_subscribers:
            data["subscribers"] = normalized_subscribers
        elif raw_subscribers is not None:
            data["subscribers"] = []

        features_payload = data.get("features")
        if isinstance(features_payload, Mapping):
            data["features"] = deepcopy(features_payload)
        elif features_payload is not None:
            data["features"] = {}

        if not isinstance(data.get("stop_allowed"), bool):
            data["stop_allowed"] = True

        status_value = data.get("status")
        if isinstance(status_value, str):
            stripped = status_value.strip()
            data["status"] = stripped or None
        if not isinstance(data.get("status"), str) or not data["status"]:
            req_sub_id = request_mapping.get("subscription_id")
            if isinstance(req_sub_id, str) and req_sub_id.strip():
                data["status"] = "attached"
            else:
                data["status"] = "created"

        return data


__all__ = [
    "MarketDataServiceClient",
    "MarketDataServiceError",
    "MarketDataServiceUnavailable",
    "MarketDataServiceResponseError",
    "MarketDataSubscriptionStartRequest",
    "MarketDataSubscriptionStopRequest",
    "MarketDataSubscriptionStopResponse",
    "MarketDataSubscriptionResponse",
    "MarketDataSubscriptionConfig",
    "MarketDataSubscriptionSubscriber",
    "MarketDataSubscriptionSubscriberView",
    "MarketDataSubscriptionStatus",
    "MarketDataSubscriptionStatusSubscriber",
    "MarketDataRangeResponse",
    "MarketDataKlineResponse",
    "MarketDataBarPayload",
    "MarketLatestBarResponse",
    "MarketLatestDOMResponse",
    "MarketLatestTickerResponse",
    "MarketDataAvailability",
    "MarketDataPriceResponse",
    "MarketDataSymbolState",
]
