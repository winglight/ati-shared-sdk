import asyncio

import pytest

from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


def test_indicator_pack_registry_exposes_runtime_supported_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    definition = engine.get_node_definition("feature.indicator_pack")
    properties = definition.config_schema["properties"]

    assert {
        "hmaLen",
        "rsiLen",
        "adxLen",
        "adxSmooth",
        "version",
        "features",
        "derivedFeatures",
    } <= set(properties)
    assert "timeframe" not in properties
    assert "indicators" not in properties
    feature_item_schema = properties["features"]["items"]
    assert feature_item_schema["additionalProperties"] is False
    assert set(feature_item_schema["properties"]) == {"id", "type", "inputs", "params", "outputs"}
    feature_properties = feature_item_schema["properties"]
    assert set(feature_properties["type"]["enum"]) >= {
        "atr",
        "bullish_bearish_candle_volume_ratio",
        "dmi",
        "ema",
        "sma",
        "wma",
        "macd",
        "bollinger_bands",
        "keltner_channels",
        "relative_volume",
        "session_vwap",
        "weighted_quadratic_regression",
    }


def test_indicator_pack_v2_validation_rejects_retired_feature_fields() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-retired-indicator-fields",
            "name": "Retired indicator fields",
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {
                        "version": "indicator_pack.v2",
                        "features": [
                            {
                                "name": "ema",
                                "type": "EMA",
                                "length": 20,
                                "inventedField": True,
                                "params": {"length": 20},
                                "outputs": ["ema20"],
                            }
                        ],
                    },
                },
            ],
            "edges": [
                {
                    "fromNodeId": "bars",
                    "toNodeId": "features",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                }
            ],
            "outputNodeId": "features",
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert {issue.code for issue in issues} >= {
        "indicator_pack_feature_fields_retired",
        "indicator_pack_feature_type_noncanonical",
    }


def test_indicator_pack_executes_dmi_with_distinct_smoothing() -> None:
    bars = [
        {
            "timestamp": f"2026-08-03T00:{index:02d}:00Z",
            "symbol": "TEST",
            "open": 100.0 + index,
            "high": 101.5 + index,
            "low": 99.5 + index,
            "close": 101.0 + index,
            "volume": 1000 + index,
        }
        for index in range(12)
    ]
    engine = StrategyStudioWorkflowEngine()
    run = asyncio.run(
        engine.debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {
                        "id": "dmi_3_2",
                        "type": "dmi",
                        "params": {"length": 3, "smoothing": 2},
                        "outputs": ["plusDi3", "minusDi3", "adx3x2"],
                    }
                ],
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert run.status == "completed", run.error
    feature_rows = run.output["data"]["featureRows"]
    assert len(feature_rows) == len(bars)
    assert feature_rows[-1]["eventTime"] == feature_rows[-1]["timestamp"]
    assert feature_rows[-1]["availableAt"] == feature_rows[-1]["end"]
    assert feature_rows[-1]["plusDi3"] is not None
    assert feature_rows[-1]["minusDi3"] is not None
    assert feature_rows[-1]["adx3x2"] is not None
    assert run.output["data"]["latest"]["plusDi3"] > run.output["data"]["latest"]["minusDi3"]


def test_indicator_pack_executes_linear_regression_without_derived_formula_expansion() -> None:
    bars = [
        {
            "timestamp": f"2026-08-03T00:{index:02d}:00Z",
            "symbol": "TEST",
            "open": 10.0 + 2.0 * index,
            "high": 11.0 + 2.0 * index,
            "low": 9.0 + 2.0 * index,
            "close": 10.0 + 2.0 * index,
            "volume": 1000.0,
        }
        for index in range(10)
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [{
                    "type": "linear_regression",
                    "inputs": {"source": "close"},
                    "params": {"length": 5},
                    "outputs": ["trend", "slope", "intercept", "r2", "correlation"],
                }],
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert run.status == "completed"
    rows = run.output["data"]["featureRows"]
    assert rows[3]["trend"] is None
    assert rows[-1]["trend"] == pytest.approx(28.0)
    assert rows[-1]["slope"] == pytest.approx(2.0)
    assert rows[-1]["intercept"] == pytest.approx(20.0)
    assert rows[-1]["r2"] == pytest.approx(1.0)
    assert rows[-1]["correlation"] == pytest.approx(1.0)


def test_indicator_pack_chains_configured_outputs_without_formula_unrolling() -> None:
    bars = [
        {
            "timestamp": f"2026-08-03T00:{index:02d}:00Z",
            "symbol": "TEST",
            "open": 10.0 + index,
            "high": 11.0 + index,
            "low": 9.0 + index,
            "close": 10.0 + index,
            "volume": 1000.0 + index,
        }
        for index in range(12)
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {
                        "type": "session_vwap",
                        "inputs": {"source": "hlc3"},
                        "params": {"sessionTimezone": "America/New_York", "resetTime": "09:30:00"},
                        "outputs": ["vwapValue"],
                    },
                    {"type": "ema", "inputs": {"source": "vwapValue"}, "params": {"length": 3}, "outputs": ["vwapEma3"]},
                    {"type": "wma", "inputs": {"source": "vwapValue"}, "params": {"length": 3}, "outputs": ["vwapWma3"]},
                    {"type": "macd", "inputs": {"source": "vwapValue"}, "params": {"fastLength": 2, "slowLength": 4, "signalLength": 2}, "outputs": ["vwapMacd", "vwapMacdSignal", "vwapMacdHistogram"]},
                    {"type": "linear_regression", "inputs": {"source": "vwapEma3"}, "params": {"length": 4}, "outputs": ["trend", "slope", "intercept", "r2", "correlation"]},
                ],
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert run.status == "completed", run.error
    latest = run.output["data"]["latest"]
    assert latest["vwapEma3"] is not None
    assert latest["vwapWma3"] is not None
    assert latest["vwapMacd"] is not None
    assert latest["trend"] is not None


def test_indicator_pack_executes_common_trend_volatility_and_volume_indicators() -> None:
    bars = [
        {
            "timestamp": f"2026-08-03T00:{index:02d}:00Z",
            "symbol": "TEST",
            "open": 100.0 + index,
            "high": 102.0 + index,
            "low": 99.0 + index,
            "close": 101.0 + index,
            "volume": 1000.0 + index * 100.0,
        }
        for index in range(30)
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {"type": "sma", "inputs": {"source": "close"}, "params": {"length": 5}, "outputs": ["sma5"]},
                    {"type": "macd", "inputs": {"source": "close"}, "params": {"fastLength": 3, "slowLength": 6, "signalLength": 2}, "outputs": ["macd3x6", "macdSignal2", "macdHist"]},
                    {"type": "bollinger_bands", "inputs": {"source": "close"}, "params": {"length": 5, "stdDevMultiplier": 2}, "outputs": ["bbMid", "bbUpper", "bbLower", "bbWidth"]},
                    {"type": "keltner_channels", "inputs": {"source": "close"}, "params": {"length": 5, "atrLength": 3, "atrMultiplier": 1.5}, "outputs": ["kcMid", "kcUpper", "kcLower"]},
                    {"type": "relative_volume", "params": {"lookback": 5}, "outputs": ["rvol5", "avgVol5"]},
                ],
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert run.status == "completed"
    latest = run.output["data"]["latest"]
    assert latest["sma5"] is not None
    assert latest["bbUpper"] > latest["bbMid"] > latest["bbLower"]
    assert latest["kcUpper"] > latest["kcMid"] > latest["kcLower"]
    assert latest["rvol5"] > 1.0
    assert latest["macd3x6"] is not None


def test_indicator_pack_decimal_scale_emits_decimal_safe_strings() -> None:
    bars = [
        {
            "timestamp": "2026-08-03T00:00:00Z",
            "symbol": "MES",
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.25,
            "volume": 10.0,
        }
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {
                        "id": "notional",
                        "type": "decimal_scale",
                        "inputs": {"source": "close"},
                        "params": {"multiplierDecimal": "50"},
                        "outputs": ["notionalDecimal"],
                    }
                ],
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert run.status == "completed"
    assert run.output["data"]["featureRows"][0]["notionalDecimal"] == "62.5"


def test_indicator_pack_materializes_declared_liquidity_sweep_for_signal_dsl() -> None:
    bars = [
        {"timestamp": "2026-08-03T00:00:00Z", "symbol": "MNQ", "open": 9.0, "high": 10.0, "low": 8.0, "close": 9.0, "volume": 1000},
        {"timestamp": "2026-08-03T00:05:00Z", "symbol": "MNQ", "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0, "volume": 1000},
        {"timestamp": "2026-08-03T00:10:00Z", "symbol": "MNQ", "open": 10.0, "high": 11.0, "low": 8.5, "close": 10.0, "volume": 1000},
        {"timestamp": "2026-08-03T00:15:00Z", "symbol": "MNQ", "open": 12.0, "high": 13.0, "low": 10.0, "close": 11.0, "volume": 1000},
    ]
    engine = StrategyStudioWorkflowEngine()
    feature_run = asyncio.run(
        engine.debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {"type": "pivot_high_low", "params": {"pivLen": 1}, "outputs": ["pivotHigh", "pivotLow"]},
                    {"type": "confirmed_pivot_pools", "params": {"maxPools": 1, "removeTakenPools": False}, "outputs": ["confirmedPivotPools"]},
                    {"type": "liquidity_sweep", "params": {}, "outputs": ["liquiditySweep"]},
                ],
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert feature_run.status == "completed"
    feature_rows = feature_run.output["data"]["featureRows"]
    assert all("liquiditySweep" in row for row in feature_rows)
    assert feature_rows[-1]["liquiditySweep"] == "bearish"

    decision_run = asyncio.run(
        engine.debug_node(
            node_type="decision.signal_rule_engine",
            config={
                "version": "signal_rule_engine.dsl.v2",
                "direction": "long_short",
                "combine": "all",
                "entryRules": [
                    {
                        "id": "bearish_liquidity_sweep",
                        "enabled": True,
                        "required": True,
                        "side": "short",
                        "left": {"type": "feature", "ref": "liquiditySweep"},
                        "operator": "eq",
                        "right": {"type": "constant", "value": "bearish"},
                    }
                ],
            },
            resolved_inputs={"features": feature_run.output},
        )
    )

    assert decision_run.status == "completed"
    assert decision_run.output["stats"]["signals"] == 1

    aliased_feature_run = asyncio.run(
        engine.debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {"type": "pivot_high_low", "params": {"pivLen": 1}, "outputs": ["customPivotHigh", "customPivotLow"]},
                    {"type": "confirmed_pivot_pools", "params": {"maxPools": 1, "removeTakenPools": False}, "outputs": ["customPools"]},
                    {"type": "liquidity_sweep", "params": {}, "outputs": ["sweepDirection"]},
                ],
            },
            resolved_inputs={"bars": bars},
        )
    )

    aliased_latest = aliased_feature_run.output["data"]["featureRows"][-1]
    assert aliased_latest["sweepDirection"] == "bearish"
    assert aliased_latest["customPools"] == aliased_latest["confirmedPivotPools"]
    assert "customPivotHigh" in aliased_latest
    assert "customPivotLow" in aliased_latest
