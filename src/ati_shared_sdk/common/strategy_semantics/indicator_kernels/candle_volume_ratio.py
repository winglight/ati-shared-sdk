from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import bullish_bearish_candle_volume_ratio_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="bullish_bearish_candle_volume_ratio", version="1.0.0", title="Bullish/Bearish Candle Volume Ratio", title_zh="多空 K 线成交量占比",
    description="Rolling bullish candle volume share among directional candles.", description_zh="滚动窗口内上涨 K 线成交量占有方向成交量的比例。",
    category="volume", aliases=("candle_volume_ratio",),
    input_ports=(InputPortDefinition("open", default_ref="bar.open"), InputPortDefinition("close", default_ref="bar.close"), InputPortDefinition("volume", default_ref="bar.volume")),
    parameters=(ParameterDefinition("lookback", "integer", 10, minimum=1), ParameterDefinition("zeroVolumeFallback", "number", 0.5)),
    output_ports=(OutputPortDefinition("ratio", default_alias="bullishVolumeRatio", nullable=False),),
)


def _batch_compute(context, inputs, parameters):
    return {"ratio": bullish_bearish_candle_volume_ratio_series(numeric_series(inputs["open"]), numeric_series(inputs["close"]), numeric_series(inputs["volume"]), int(parameters["lookback"]), float(parameters["zeroVolumeFallback"]))}


def _compute(context, inputs, parameters):
    from .finite_multi_input_replay import compute_finite_multi_input
    return compute_finite_multi_input(context, inputs, parameters, kernel="bullish_bearish_candle_volume_ratio",
        history=int(parameters["lookback"]), batch=_batch_compute)


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
