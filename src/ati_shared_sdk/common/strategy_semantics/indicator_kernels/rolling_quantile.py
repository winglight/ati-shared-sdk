from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.rolling_statistics import rolling_quantile, validate_rolling_window
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series

DEFINITION = IndicatorDefinition(
    name="rolling_quantile", version="1.0.0", title="Rolling Quantile", title_zh="滚动分位数",
    description="Linear-interpolated quantile over a causal rolling-bar sample.", description_zh="在因果滚动 K 线样本上计算线性插值分位数。",
    category="statistics", input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("window", "object", {"type": "rolling_bars", "bars": 20}, control="rolling-window"), ParameterDefinition("minimumPeriods", "integer", 20, minimum=1), ParameterDefinition("includeCurrent", "boolean", True), ParameterDefinition("quantile", "number", 0.5, minimum=0, maximum=1), ParameterDefinition("interpolation", "string", "linear", enum=("linear",))),
    output_ports=(OutputPortDefinition("value", default_alias="rollingQuantile"),),
)
def _validate(inputs, parameters):
    validate_rolling_window(parameters)
    if parameters["interpolation"] != "linear": raise ValueError("interpolation must be linear.")
def _history(parameters):
    bars, _, include = validate_rolling_window(parameters); return bars + (0 if include else 1)
def _batch_compute(context, inputs, parameters):
    bars, minimum, include = validate_rolling_window(parameters)
    return {"value": rolling_quantile(numeric_series(inputs["source"]), window=bars, minimum_periods=minimum, include_current=include, quantile=float(parameters["quantile"]))}
def _compute(context, inputs, parameters):
    from .finite_window_replay import compute_finite_window
    return compute_finite_window(context, inputs, parameters, kernel="rolling_quantile",
                                 history=_history(parameters), batch=_batch_compute)

KERNEL = CallableIndicatorKernel(DEFINITION, _compute, validate=_validate, required_history=_history)
