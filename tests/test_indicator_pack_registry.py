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
        "ema",
        "session_vwap",
        "weighted_quadratic_regression",
    }
