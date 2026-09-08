from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.market_data.api import MarketDataRangeResponse
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
    WorkflowExecutionContext,
    _bars_are_current_for_realtime,
)
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition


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
    assert output["data"]["bars"][0]["end"] == "2026-07-28T04:05:00+00:00"
    assert output["data"]["bars"][0]["is_closed"] is True


def test_backtest_allows_empty_explicit_higher_timeframe_subscription_before_first_close() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "causal-empty-higher-timeframe",
            "name": "Causal empty higher timeframe",
            "executionProfile": {"mode": "research", "symbol": "MES", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars-1d",
                    "type": "source.market_bars",
                    "title": "Daily bars",
                    "config": {"symbol": "MES", "timeframe": "1d"},
                }
            ],
            "edges": [],
        }
    )
    node = workflow.nodes[0]
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={"bars-1d": {"symbol": "MES", "timeframe": "1d", "bars": []}},
        variables={"runtimeMode": "backtest", "symbol": "MES", "timeframe": "5m"},
    )

    output = asyncio.run(StrategyStudioWorkflowEngine()._execute_market_bars(node, {}, context))

    assert output["bars"] == []
    assert output["effectiveBars"] == 0
    assert output["timeframe"] == "1d"


def test_backtest_indicator_pack_propagates_empty_higher_timeframe_until_first_close() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "causal-empty-higher-timeframe-features",
            "name": "Causal empty higher timeframe features",
            "executionProfile": {"mode": "research", "symbol": "MES", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "features-1d",
                    "type": "feature.indicator_pack",
                    "title": "Daily features",
                    "config": {"features": [{"type": "dmi", "params": {"length": 14}, "outputs": ["plusDi", "minusDi", "adx"]}]},
                }
            ],
            "edges": [],
        }
    )
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={},
        variables={"runtimeMode": "backtest", "symbol": "MES", "timeframe": "5m"},
    )
    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_indicator_pack(
            workflow.nodes[0], {"bars": []}, context
        )
    )

    assert output["data"]["latest"] == {}
    assert output["data"]["featureRows"] == []
    assert output["trace"]["reasons"] == ["awaiting_first_closed_source_bar"]


def _closed_bars_ending_at(
    end_at: datetime,
    *,
    count: int,
    interval: timedelta,
) -> list[dict[str, object]]:
    return [
        {
            "timestamp": (end_at - interval * (count - index)).isoformat(),
            "end": (end_at - interval * (count - index - 1)).isoformat(),
            "is_closed": True,
            "open": 100.0 + index,
            "high": 101.0 + index,
            "low": 99.0 + index,
            "close": 100.5 + index,
            "volume": 1000 + index,
        }
        for index in range(count)
    ]


def test_realtime_trigger_uses_event_time_instead_of_wall_clock_for_freshness() -> None:
    trigger_at = datetime(2026, 9, 7, 17, 0, tzinfo=UTC)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "realtime-trigger-clock",
            "name": "Realtime trigger clock",
            "executionProfile": {"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars-5m",
                    "type": "source.market_bars",
                    "title": "MNQ 5m",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
                }
            ],
            "edges": [],
        }
    )
    bars = _closed_bars_ending_at(trigger_at, count=50, interval=timedelta(minutes=5))
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={"bars-5m": bars},
        variables={
            "runtimeMode": "realtime",
            "eventTimestamp": trigger_at.isoformat(),
            "triggerTimeframe": "5m",
        },
    )

    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_market_bars(
            workflow.nodes[0], {}, context
        )
    )

    assert output["source"] == "inline"
    assert output["effectiveBars"] == 50


def test_realtime_non_trigger_timeframe_accepts_latest_closed_asof_bars() -> None:
    trigger_at = datetime(2026, 9, 8, 5, 45, tzinfo=UTC)
    last_daily_close = datetime(2026, 9, 5, 0, 0, tzinfo=UTC)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "realtime-multi-timeframe-asof",
            "name": "Realtime multi-timeframe ASOF",
            "executionProfile": {"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars-1d",
                    "type": "source.market_bars",
                    "title": "MNQ daily",
                    "config": {"symbol": "MNQ", "timeframe": "1d", "lookbackBars": 50},
                }
            ],
            "edges": [],
        }
    )
    bars = _closed_bars_ending_at(last_daily_close, count=50, interval=timedelta(days=1))
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={"bars-1d": bars},
        variables={
            "runtimeMode": "realtime",
            "eventTimestamp": trigger_at.isoformat(),
            "triggerTimeframe": "5m",
        },
    )

    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_market_bars(
            workflow.nodes[0], {}, context
        )
    )

    assert output["source"] == "inline"
    assert output["bars"][-1]["end"] == last_daily_close.isoformat()


def test_cme_daily_freshness_skips_weekend_and_labor_day() -> None:
    now = datetime(2026, 9, 8, 5, 45, tzinfo=UTC)
    friday_daily_boundary = datetime(2026, 9, 5, 0, 0, tzinfo=UTC)
    bars = _closed_bars_ending_at(
        friday_daily_boundary,
        count=50,
        interval=timedelta(days=1),
    )

    assert (
        _bars_are_current_for_realtime(
            bars,
            symbol="MNQ",
            timeframe="1d",
            interval_seconds=86400,
            now=now,
        )
        is True
    )


def test_intraday_freshness_ignores_weekend_closed_time() -> None:
    friday_close = datetime(2026, 1, 2, 22, 0, tzinfo=UTC)
    sunday_before_open = datetime(2026, 1, 4, 22, 30, tzinfo=UTC)
    bars = _closed_bars_ending_at(
        friday_close,
        count=50,
        interval=timedelta(minutes=5),
    )

    assert (
        _bars_are_current_for_realtime(
            bars,
            symbol="MNQ",
            timeframe="5m",
            interval_seconds=300,
            now=sunday_before_open,
        )
        is True
    )


def test_intraday_freshness_detects_a_missing_open_session() -> None:
    thursday_close = datetime(2026, 1, 8, 22, 0, tzinfo=UTC)
    friday_close = datetime(2026, 1, 9, 22, 0, tzinfo=UTC)
    bars = _closed_bars_ending_at(
        thursday_close,
        count=50,
        interval=timedelta(minutes=5),
    )

    assert (
        _bars_are_current_for_realtime(
            bars,
            symbol="MNQ",
            timeframe="5m",
            interval_seconds=300,
            now=friday_close,
        )
        is False
    )


def test_realtime_trigger_timeframe_still_rejects_stale_bars() -> None:
    last_close = datetime(2026, 9, 8, 5, 35, tzinfo=UTC)
    trigger_at = datetime(2026, 9, 8, 5, 45, tzinfo=UTC)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "realtime-stale-trigger",
            "name": "Realtime stale trigger",
            "executionProfile": {"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars-5m",
                    "type": "source.market_bars",
                    "title": "MNQ 5m",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
                }
            ],
            "edges": [],
        }
    )
    bars = _closed_bars_ending_at(last_close, count=50, interval=timedelta(minutes=5))
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={"bars-5m": bars},
        variables={
            "runtimeMode": "realtime",
            "eventTimestamp": trigger_at.isoformat(),
            "triggerTimeframe": "5m",
        },
    )

    with pytest.raises(RuntimeError, match="market data service is not configured"):
        asyncio.run(
            StrategyStudioWorkflowEngine()._execute_market_bars(
                workflow.nodes[0], {}, context
            )
        )


def test_source_lookback_uses_declarative_features_and_rolling_window() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "derived-spread-lookback",
            "name": "Derived spread lookback",
            "executionProfile": {"mode": "research", "symbol": "MES", "timeframe": "1d"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MES", "timeframe": "1d"},
                },
                {
                    "nodeId": "derived",
                    "type": "feature.indicator_pack",
                    "title": "Derived close",
                    "config": {
                        "version": "indicator_pack.v2",
                        "features": [],
                        "derivedFeatures": {"signalValue": "close * 50"},
                    },
                },
                {
                    "nodeId": "stats",
                    "type": "feature.rolling_statistics",
                    "title": "Rolling stats",
                    "config": {
                        "version": "feature_rolling_statistics.v1",
                        "valueField": "signalValue",
                        "window": 50,
                        "minimumPeriods": 50,
                    },
                },
            ],
            "edges": [
                {
                    "edgeId": "bars-derived",
                    "fromNodeId": "bars",
                    "toNodeId": "derived",
                    "toInputKey": "bars",
                },
                {
                    "edgeId": "derived-stats",
                    "fromNodeId": "derived",
                    "toNodeId": "stats",
                    "toInputKey": "features",
                },
            ],
        }
    )

    assert StrategyStudioWorkflowEngine()._required_lookback_for_node(workflow, "bars") == 50


def test_unversioned_indicator_fields_preserve_legacy_warmup_through_adapter() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "legacy-indicator-lookback",
            "name": "Legacy indicator lookback",
            "executionProfile": {"mode": "research", "symbol": "MES", "timeframe": "1d"},
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars"},
                {
                    "nodeId": "legacy",
                    "type": "feature.indicator_pack",
                    "title": "Legacy indicators",
                    "config": {"hmaLen": 30, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
                },
            ],
            "edges": [
                {
                    "edgeId": "bars-legacy",
                    "fromNodeId": "bars",
                    "toNodeId": "legacy",
                    "toInputKey": "bars",
                }
            ],
        }
    )

    assert StrategyStudioWorkflowEngine()._required_lookback_for_node(workflow, "bars") == 90


def test_market_bars_lookback_is_total_budget_not_additive_warmup() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "total-lookback-budget",
            "name": "Total lookback budget",
            "executionProfile": {"mode": "research", "symbol": "BTC/USDT", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {
                        "symbol": "BTC/USDT",
                        "timeframe": "5m",
                        "lookbackBars": 720,
                    },
                },
                {
                    "nodeId": "trend",
                    "type": "strategy.trend_tracker",
                    "title": "Trend",
                    "config": {"hmaLen": 30, "rsiLen": 14, "autoLen": 600},
                },
            ],
            "edges": [
                {
                    "edgeId": "bars-trend",
                    "fromNodeId": "bars",
                    "toNodeId": "trend",
                    "toInputKey": "bars",
                }
            ],
        }
    )
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = [
        {
            "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "open": 100 + index,
            "high": 101 + index,
            "low": 99 + index,
            "close": 100 + index,
            "volume": 1,
        }
        for index in range(720)
    ]
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={"bars": bars},
        variables={"runtimeMode": "research"},
    )

    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_market_bars(
            workflow.nodes[0], {}, context
        )
    )

    assert output["requestedBars"] == 720
    assert output["minimumRequiredBars"] == 620
    assert output["effectiveBars"] == 720
    assert len(output["bars"]) == 720


def test_asof_node_accepts_empty_context_frame_before_first_closed_bar() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "causal-empty-asof-context",
            "name": "Causal empty ASOF context",
            "executionProfile": {"mode": "research", "symbol": "MES", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "asof",
                    "type": "feature.asof_join",
                    "title": "ASOF",
                    "config": {
                        "version": "feature_asof_join.v1",
                        "direction": "backward",
                        "requireClosed": True,
                        "missingMatchPolicy": "null",
                    },
                }
            ],
            "edges": [],
        }
    )
    context = WorkflowExecutionContext(workflow=workflow, inputs={}, variables={"runtimeMode": "backtest"})
    primary_row = {"symbol": "MES", "end": "2026-01-02T00:05:00Z", "close": 100.0}

    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_feature_asof_join(
            workflow.nodes[0],
            {
                "primary": {"data": {"featureRows": [primary_row]}},
                "contextFeaturesList": [{"data": {"featureRows": []}}],
            },
            context,
        )
    )

    assert output["data"]["featureRows"] == [primary_row]
    assert output["stats"]["contextFrames"] == 1
