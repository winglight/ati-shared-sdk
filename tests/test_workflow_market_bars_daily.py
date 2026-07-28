from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from ati_shared_sdk.common.market_data.api import MarketDataRangeResponse
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


class _HistoricalClient:
    base_url = "http://market-data"

    def __init__(self) -> None:
        self.request_end: datetime | None = None

    async def fetch_historical(self, **kwargs):
        self.request_end = kwargs["end"]
        return MarketDataRangeResponse.model_validate(
            {
                "symbol": "MNQ",
                "timeframe": "1d",
                "count": 2,
                "items": [
                    {
                        "timestamp": "2026-07-27T04:00:00+00:00",
                        "start": "2026-07-27T00:00:00+00:00",
                        "end": "2026-07-28T00:00:00+00:00",
                        "is_closed": True,
                        "open": 1,
                        "high": 2,
                        "low": 0,
                        "close": 1,
                    },
                    {
                        "timestamp": "2026-07-28T04:00:00+00:00",
                        "start": "2026-07-28T00:00:00+00:00",
                        "end": "2026-07-29T00:00:00+00:00",
                        "is_closed": True,
                        "open": 1,
                        "high": 2,
                        "low": 0,
                        "close": 1,
                    },
                ],
            }
        )


def test_cme_daily_query_uses_explicit_close_boundary() -> None:
    client = _HistoricalClient()
    engine = StrategyStudioWorkflowEngine(market_data_client=client)
    evaluation_at = datetime(2026, 7, 28, 2, 0, tzinfo=UTC)

    bars = asyncio.run(
        engine._load_bars_from_api(
            symbol="MNQ",
            timeframe="1d",
            start=evaluation_at - timedelta(days=300),
            end=evaluation_at,
        )
    )

    assert client.request_end == evaluation_at + timedelta(days=1)
    assert [datetime.fromisoformat(bar["end"].replace("Z", "+00:00")) for bar in bars] == [
        datetime(2026, 7, 28, 0, 0, tzinfo=UTC)
    ]


def test_market_bars_output_carries_symbol_and_timeframe_on_each_row() -> None:
    engine = StrategyStudioWorkflowEngine()

    output = engine._build_market_bars_output(
        {
            "symbol": "MNQ",
            "timeframe": "5m",
            "bars": [
                {
                    "timestamp": "2026-07-28T04:00:00+00:00",
                    "open": 1,
                    "high": 2,
                    "low": 0,
                    "close": 1,
                    "volume": 10,
                }
            ],
        }
    )

    assert output["data"]["bars"][0]["symbol"] == "MNQ"
    assert output["data"]["bars"][0]["timeframe"] == "5m"
