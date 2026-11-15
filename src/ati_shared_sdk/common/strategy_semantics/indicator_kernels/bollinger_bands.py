from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import bollinger_band_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="bollinger_bands", version="1.0.0", title="Bollinger Bands", title_zh="布林带",
    description="Moving average bands separated by population standard deviation.", description_zh="以总体标准差围绕移动平均线构造的波动带。",
    category="volatility", aliases=("bbands", "bollinger"),
    input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("length", "integer", 20, minimum=1), ParameterDefinition("stdDevMultiplier", "number", 2.0, exclusive_minimum=0)),
    output_ports=(OutputPortDefinition("middle", default_alias="bollingerMiddle"), OutputPortDefinition("upper", default_alias="bollingerUpper"), OutputPortDefinition("lower", default_alias="bollingerLower"), OutputPortDefinition("bandwidth", default_alias="bollingerBandwidth")),
)


def _batch_compute(context, inputs, parameters):
    values = bollinger_band_series(numeric_series(inputs["source"]), int(parameters["length"]), float(parameters["stdDevMultiplier"]))
    return dict(zip(("middle", "upper", "lower", "bandwidth"), values, strict=True))


def _compute(context, inputs, parameters):
    from .finite_multi_input_replay import compute_finite_multi_input
    return compute_finite_multi_input(context, inputs, parameters, kernel="bollinger_bands",
        history=int(parameters["length"]), batch=_batch_compute)


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
