import asyncio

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
        "timeframe",
        "version",
        "features",
        "derivedFeatures",
    } <= set(properties)
    assert "indicators" not in properties
    feature_properties = properties["features"]["items"]["properties"]
    assert set(feature_properties["type"]["enum"]) >= {
        "atr",
        "bullish_bearish_candle_volume_ratio",
        "dmi",
        "ema",
        "sma",
        "macd",
        "bollinger_bands",
        "keltner_channels",
        "relative_volume",
        "session_vwap",
        "weighted_quadratic_regression",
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

    assert run.status == "completed"
    feature_rows = run.output["data"]["featureRows"]
    assert len(feature_rows) == len(bars)
    assert feature_rows[-1]["eventTime"] == feature_rows[-1]["timestamp"]
    assert feature_rows[-1]["availableAt"] == feature_rows[-1]["end"]
    assert feature_rows[-1]["plusDi3"] is not None
    assert feature_rows[-1]["minusDi3"] is not None
    assert feature_rows[-1]["adx3x2"] is not None
    assert run.output["data"]["latest"]["plusDi3"] > run.output["data"]["latest"]["minusDi3"]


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
