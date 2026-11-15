from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.quadratic_projection import weighted_quadratic_projection

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="weighted_quadratic_regression", version="1.0.0", title="Weighted Quadratic Regression", title_zh="加权二次回归",
    description="Recent-weighted causal quadratic projection.", description_zh="强调近期观测的因果二次曲线投影。",
    category="statistics", aliases=("quadratic_projection",),
    input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("lookback", "integer", 50, minimum=3), ParameterDefinition("forecastHorizon", "integer", 20, minimum=1), ParameterDefinition("weighting", "string", "recent_linear", enum=("recent_linear",)), ParameterDefinition("weightStrength", "number", 1.0)),
    output_ports=(OutputPortDefinition("projectedFinal", default_alias="projectedFinal"), OutputPortDefinition("projectionSlope", default_alias="projectionSlope"), OutputPortDefinition("rSquared", default_alias="regressionRSquared")),
)


def _batch_compute(context, inputs, parameters):
    source = numeric_series(inputs["source"])
    rows = [weighted_quadratic_projection(source, index, int(parameters["lookback"]), int(parameters["forecastHorizon"]), float(parameters["weightStrength"])) for index in range(len(source))]
    return {name: [row[index] for row in rows] for index, name in enumerate(("projectedFinal", "projectionSlope", "rSquared"))}


def _compute(context, inputs, parameters):
    from .finite_multi_input_replay import compute_finite_multi_input
    return compute_finite_multi_input(context, inputs, parameters, kernel="weighted_quadratic_regression",
        history=int(parameters["lookback"]), batch=_batch_compute)


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
