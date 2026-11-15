from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.rolling_statistics import rolling_zscore, validate_rolling_window
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series

DEFINITION = IndicatorDefinition(
    name="rolling_zscore", version="1.0.0", title="Rolling Z-Score", title_zh="滚动 Z 分数",
    description="Current value normalized by the causal rolling population mean and deviation.", description_zh="使用因果滚动总体均值与标准差标准化当前值。",
    category="statistics", input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("window", "object", {"type": "rolling_bars", "bars": 20}, control="rolling-window"), ParameterDefinition("minimumPeriods", "integer", 20, minimum=1), ParameterDefinition("includeCurrent", "boolean", True)),
    output_ports=(OutputPortDefinition("value", default_alias="rollingZScore"),),
)
def _validate(inputs, parameters): validate_rolling_window(parameters)
def _history(parameters):
    bars, _, include = validate_rolling_window(parameters); return bars + (0 if include else 1)
def _batch_compute(context, inputs, parameters):
    bars, minimum, include = validate_rolling_window(parameters)
    return {"value": rolling_zscore(numeric_series(inputs["source"]), window=bars, minimum_periods=minimum, include_current=include)}
def _compute(context, inputs, parameters):
    from .finite_window_replay import compute_finite_window
    return compute_finite_window(context, inputs, parameters, kernel="rolling_zscore",
                                 history=_history(parameters), batch=_batch_compute)

KERNEL = CallableIndicatorKernel(DEFINITION, _compute, validate=_validate, required_history=_history)
