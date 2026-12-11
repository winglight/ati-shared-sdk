from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.dto import (
    BrokerHistoricalNewsRequest,
    ScreenerDiscoveryRequest,
)
from ati_shared_sdk.common.broker.errors import BrokerContractError, BrokerError


class _Listener:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = iter(messages)
        self.closed = False

    def __aiter__(self) -> "_Listener":
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._messages)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def aclose(self) -> None:
        self.closed = True


class _PubSub:
    def __init__(self, listener: _Listener) -> None:
        self.listener = listener
        self.channel: str | None = None

    async def listen(self, channel: str) -> _Listener:
        self.channel = channel
        return self.listener


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_replay", [True, False])
async def test_live_last_repairs_a_missing_mnq_print_without_reopening(complete_replay):
    now = datetime.now(UTC)

    def event(sequence, price, seconds_ago):
        return {"stream_id": "mnq-last", "stream_type": "tick_by_tick", "sequence": sequence,
                "event_kind": "data", "payload": {"price": price, "size": 1,
                    "time": (now - timedelta(seconds=seconds_ago)).isoformat()}}

    first = event(51, 26055.75, 2)
    missed_touch = event(52, 26031.25, 1)
    following = event(53, 26045.00, 0)
    listener = _Listener([first, following, missed_touch, event(54, 26045.50, 0)])
    client = BrokerRunnerClient(object())
    client._pubsub = _PubSub(listener)
    client._delete = AsyncMock()
    calls = []

    async def post(path, payload, **kwargs):
        calls.append((path, payload))
        if path == "/broker/streams/tick-by-tick":
            return {"stream_id": "mnq-last", "channel": "fixture", "owner_id": "fixture-owner", "replayable": True}
        if path == "/broker/streams/mnq-last/last-replay":
            if payload["first"] == 1:  # Cover activation races as well as interruptions.
                return {"events": [event(sequence, 26055.75, 2) for sequence in range(1, 51)]}
            return {"events": [missed_touch] if complete_replay else []}
        raise AssertionError(path)

    client._post = post
    stream = await client.stream_tick_by_tick_data({"symbol": "MNQ"}, tick_type="Last")
    try:
        for _ in range(51):
            assert (await anext(stream))["price"] == 26055.75
        if complete_replay:
            assert [(await anext(stream))["price"] for _ in range(3)] == [26031.25, 26045.00, 26045.50]
            assert stream.last_sequence == 54
        else:
            with pytest.raises(BrokerError) as error:
                await anext(stream)
            assert error.value.code == "broker_last_replay_unavailable"
            assert stream.last_sequence == 51
        assert calls[-1] == ("/broker/streams/mnq-last/last-replay",
                             {"owner_id": "fixture-owner", "first": 52, "last": 52})
        assert sum(path == "/broker/streams/tick-by-tick" for path, _ in calls) == 1
    finally:
        await stream.aclose()


def _request() -> ScreenerDiscoveryRequest:
    return ScreenerDiscoveryRequest(
        source_key="TOP_PERC_GAIN",
        instrument="STK",
        location_code="STK.US.MAJOR",
    )


@pytest.mark.asyncio
async def test_historical_bar_stream_activates_after_redis_listener_is_attached() -> None:
    listener = _Listener([])
    pubsub = _PubSub(listener)
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]
    client._pubsub = pubsub  # type: ignore[assignment]  # noqa: SLF001
    calls: list[tuple[str, dict[str, Any]]] = []

    async def post(path: str, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        calls.append((path, payload))
        if path == "/broker/streams/historical-bars":
            return {
                "stream_id": "bars-stream-1",
                "channel": "broker_runner.stream.bars-stream-1",
                "req_id": 17,
                "owner_id": payload["owner_id"],
                "heartbeat_timeout_seconds": payload["heartbeat_timeout_seconds"],
                "activation_required": True,
            }
        return {"accepted": True}

    async def delete(_path: str) -> dict[str, Any]:
        return {"stopped": True}

    client._post = post  # type: ignore[method-assign]  # noqa: SLF001
    client._delete = delete  # type: ignore[method-assign]  # noqa: SLF001

    stream = await client.stream_historical_bars(
        {"symbol": "MNQ", "secType": "FUT", "exchange": "CME"},
        bar_size="1 hour",
        emit_history=False,
    )

    assert calls[0][0] == "/broker/streams/historical-bars"
    assert calls[0][1]["owner_id"].startswith("broker-runner-client:")
    assert calls[0][1]["heartbeat_timeout_seconds"] == 90.0
    assert pubsub.channel == "broker_runner.stream.bars-stream-1"
    assert calls[1] == (
        "/broker/streams/bars-stream-1/heartbeat",
        {"owner_id": calls[0][1]["owner_id"]},
    )
    await stream.aclose()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_scanner_parameters_are_fetched_only_through_runner_rest() -> None:
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]

    async def get(path: str, **_kwargs: Any) -> dict[str, Any]:
        assert path == "/broker/scanner/parameters"
        return {"xml": "<ScanParameterResponse />"}

    client._get = get  # type: ignore[method-assign]  # noqa: SLF001
    assert await client.get_scanner_parameters() == "<ScanParameterResponse />"


@pytest.mark.asyncio
async def test_scanner_parameters_reject_missing_xml() -> None:
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]

    async def get(_path: str, **_kwargs: Any) -> dict[str, Any]:
        return {"xml": ""}

    client._get = get  # type: ignore[method-assign]  # noqa: SLF001
    with pytest.raises(BrokerContractError):
        await client.get_scanner_parameters()


@pytest.mark.asyncio
async def test_scanner_stream_uses_runner_rest_and_normalizes_redis_snapshot() -> None:
    now = datetime.now(UTC)
    listener = _Listener(
        [
            {
                "event_kind": "data",
                "sequence": 1,
                "payload": {
                    "source_key": "TOP_PERC_GAIN",
                    "received_at": now.isoformat(),
                    "replace": True,
                    "native_request_id": 41,
                    "rows": [
                        {
                            "rank": 0,
                            "symbol": "AAPL",
                            "contract_id": 265598,
                        }
                    ],
                },
            }
        ]
    )
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]
    client._pubsub = _PubSub(listener)  # type: ignore[assignment]  # noqa: SLF001
    calls: list[tuple[str, dict[str, Any]]] = []

    async def post(path: str, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        calls.append((path, payload))
        if path == "/broker/streams/scanner":
            return {
                "stream_id": "stream-1",
                "channel": "broker_runner.stream.stream-1",
                "req_id": 41,
                "owner_id": payload["owner_id"],
                "heartbeat_timeout_seconds": 90.0,
                "activation_required": True,
            }
        return {"accepted": True}

    deleted: list[str] = []

    async def delete(path: str) -> dict[str, Any]:
        deleted.append(path)
        return {"stopped": True}

    client._post = post  # type: ignore[method-assign]  # noqa: SLF001
    client._delete = delete  # type: ignore[method-assign]  # noqa: SLF001

    stream = await client.stream_scanner_data(_request())
    snapshot = await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]

    assert calls[0][0] == "/broker/streams/scanner"
    assert calls[0][1]["request"]["source_key"] == "TOP_PERC_GAIN"
    assert calls[1][0] == "/broker/streams/stream-1/heartbeat"
    assert snapshot.rows[0].symbol == "AAPL"
    assert snapshot.native_request_id == 41
    assert deleted == ["/broker/streams/stream-1"]
    assert listener.closed is True


@pytest.mark.asyncio
async def test_scanner_stream_preserves_stable_runner_error() -> None:
    listener = _Listener(
        [
            {
                "event_kind": "status",
                "payload": {
                    "status": "ERROR",
                    "error": {
                        "code": "screener_scanner_subscription_limit",
                        "message": "scanner limit reached",
                        "details": {"nativeCode": 322},
                    },
                },
            }
        ]
    )
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]
    client._pubsub = _PubSub(listener)  # type: ignore[assignment]  # noqa: SLF001

    async def post(_path: str, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        return {
            "stream_id": "stream-2",
            "channel": "broker_runner.stream.stream-2",
            "owner_id": payload["owner_id"],
            "heartbeat_timeout_seconds": 90.0,
            "activation_required": True,
        }

    client._post = post  # type: ignore[method-assign]  # noqa: SLF001
    stream = await client.stream_scanner_data(_request())

    with pytest.raises(BrokerError) as error:
        await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]

    assert error.value.code == "screener_scanner_subscription_limit"
    assert error.value.details == {"nativeCode": 322}


@pytest.mark.asyncio
async def test_remote_stream_rejects_sequence_gap_and_exposes_last_sequence() -> None:
    now = datetime.now(UTC)
    listener = _Listener(
        [
            {
                "event_kind": "data",
                "sequence": 1,
                "payload": {
                    "source_key": "TOP_PERC_GAIN",
                    "received_at": now.isoformat(),
                    "replace": True,
                    "rows": [],
                },
            },
            {
                "event_kind": "data",
                "sequence": 3,
                "payload": {
                    "source_key": "TOP_PERC_GAIN",
                    "received_at": now.isoformat(),
                    "replace": True,
                    "rows": [],
                },
            },
        ]
    )
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]
    client._pubsub = _PubSub(listener)  # type: ignore[assignment]  # noqa: SLF001

    async def post(_path: str, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        return {
            "stream_id": "stream-gap",
            "channel": "broker_runner.stream.stream-gap",
            "owner_id": payload["owner_id"],
            "heartbeat_timeout_seconds": 90.0,
            "activation_required": True,
        }

    client._post = post  # type: ignore[method-assign]  # noqa: SLF001
    stream = await client.stream_scanner_data(_request())
    await anext(stream)
    assert stream.last_sequence == 1  # type: ignore[attr-defined]
    with pytest.raises(BrokerError) as error:
        await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]

    assert error.value.code == "screeners_stream_sequence_gap"
    assert error.value.details == {
        "streamId": "stream-gap",
        "expected": 2,
        "actual": 3,
    }


@pytest.mark.asyncio
async def test_news_queries_remain_metadata_only() -> None:
    now = datetime.now(UTC)
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]

    async def get(path: str, **_kwargs: Any) -> dict[str, Any]:
        assert path == "/broker/news/providers"
        return {"items": [{"code": "DJNL", "name": "Dow Jones"}]}

    async def post(path: str, _payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        assert path == "/broker/news/historical"
        return {
            "items": [
                {
                    "article_id": "article-1",
                    "provider_code": "DJNL",
                    "published_at": now.isoformat(),
                    "headline": "Example headline",
                    "article_body": "must not escape the Runner contract",
                }
            ]
        }

    client._get = get  # type: ignore[method-assign]  # noqa: SLF001
    client._post = post  # type: ignore[method-assign]  # noqa: SLF001

    providers = await client.request_news_providers()
    items = await client.request_historical_news(
        BrokerHistoricalNewsRequest(
            contract_id=265598,
            provider_codes=("DJNL",),
            start_at=now - timedelta(days=1),
            end_at=now,
        )
    )

    assert providers[0].code == "DJNL"
    assert items[0].headline == "Example headline"
    assert not hasattr(items[0], "article_body")
