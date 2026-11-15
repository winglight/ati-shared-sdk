from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import linear_regression_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="linear_regression", version="1.0.0", title="Rolling Linear Regression", title_zh="滚动线性回归",
    description="Causal rolling least-squares line and fit statistics.", description_zh="因果滚动最小二乘直线及拟合统计。",
    category="statistics", aliases=("linreg", "rolling_linear_regression", "least_squares_regression"),
    input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("length", "integer", 50, minimum=2, unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="linearRegression"), OutputPortDefinition("slope", default_alias="linearRegressionSlope"), OutputPortDefinition("intercept", default_alias="linearRegressionIntercept"), OutputPortDefinition("rSquared", default_alias="linearRegressionRSquared"), OutputPortDefinition("correlation", default_alias="linearRegressionCorrelation")),
)


def _compute(context, inputs, parameters):
    values = linear_regression_series(numeric_series(inputs["source"]), int(parameters["length"]), state=context.replay_state)
    return dict(zip(("value", "slope", "intercept", "rSquared", "correlation"), values, strict=True))


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
