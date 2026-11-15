from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.rolling_statistics import rolling_mean, validate_rolling_window
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series

DEFINITION = IndicatorDefinition(
    name="rolling_mean", version="1.0.0", title="Rolling Mean", title_zh="滚动均值",
    description="Causal arithmetic mean over a configured rolling-bar window.", description_zh="在配置的滚动 K 线窗口上计算因果算术均值。",
    category="statistics", input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("window", "object", {"type": "rolling_bars", "bars": 20}, control="rolling-window"), ParameterDefinition("minimumPeriods", "integer", 20, minimum=1), ParameterDefinition("includeCurrent", "boolean", True)),
    output_ports=(OutputPortDefinition("value", default_alias="rollingMean"),),
)

def _validate(inputs, parameters): validate_rolling_window(parameters)
def _history(parameters):
    bars, _, include = validate_rolling_window(parameters)
    return bars + (0 if include else 1)
def _batch_compute(context, inputs, parameters):
    bars, minimum, include = validate_rolling_window(parameters)
    return {"value": rolling_mean(numeric_series(inputs["source"]), window=bars, minimum_periods=minimum, include_current=include)}

def _compute(context, inputs, parameters):
    from .finite_window_replay import compute_finite_window
    return compute_finite_window(context, inputs, parameters, kernel="rolling_mean",
                                 history=_history(parameters), batch=_batch_compute)

KERNEL = CallableIndicatorKernel(DEFINITION, _compute, validate=_validate, required_history=_history)
