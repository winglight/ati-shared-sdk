from __future__ import annotations

from collections.abc import Sequence

from ati_shared_sdk.common.strategy_semantics.indicators import lorentzian_classification_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series
from .finite_multi_input_replay import compute_finite_multi_input


DEFINITION = IndicatorDefinition(
    name="lorentzian_classification", version="1.0.0", title="Lorentzian Classification", title_zh="Lorentzian 分类器",
    description="Causal nearest-neighbor classifier using Lorentzian distance.", description_zh="使用 Lorentzian 距离的因果近邻分类器。",
    category="classification", aliases=("lorentzian",),
    input_ports=(InputPortDefinition("close", default_ref="bar.close"), InputPortDefinition("features", data_type="seriesList<number>", multiple=True, default_ref="bar.close")),
    parameters=(ParameterDefinition("neighborsCount", "integer", 8, minimum=1), ParameterDefinition("maxBarsBack", "integer", 200, minimum=1), ParameterDefinition("predictionHorizonBars", "integer", 4, minimum=1), ParameterDefinition("chronologicalSpacingBars", "integer", 4, minimum=1)),
    output_ports=(OutputPortDefinition("prediction", default_alias="lorentzianPrediction"), OutputPortDefinition("signal", data_type="series<integer|null>", default_alias="lorentzianSignal")),
)


def _compute(context, inputs, parameters):
    raw_features = inputs["features"]
    feature_series = [numeric_series(item) for item in raw_features if isinstance(item, Sequence) and not isinstance(item, (str, bytes))]
    aligned = {"close": numeric_series(inputs["close"]),
               **{f"feature{index}": values for index, values in enumerate(feature_series)}}
    def batch(_context, values, params):
        prediction, signal = lorentzian_classification_series(
            values["close"], [values[f"feature{index}"] for index in range(len(feature_series))],
            neighbors_count=int(params["neighborsCount"]), max_bars_back=int(params["maxBarsBack"]),
            prediction_horizon=int(params["predictionHorizonBars"]),
            chronological_spacing=int(params["chronologicalSpacingBars"]))
        return {"prediction": prediction, "signal": signal}
    # Candidate distances and tie ordering depend only on this exact suffix.
    # Spacing uses index differences, never the absolute page index.
    return compute_finite_multi_input(context, aligned, parameters,
        kernel="lorentzian_classification", history=max(int(parameters["maxBarsBack"]), 1) + 1, batch=batch)


def _validate(inputs, parameters):
    references = inputs.get("features")
    if references is None or not getattr(references, "refs", ()):
        raise ValueError("features must contain at least one feature series reference.")


KERNEL = CallableIndicatorKernel(
    DEFINITION,
    _compute,
    validate=_validate,
    required_history=lambda parameters: int(parameters["maxBarsBack"]) + int(parameters["predictionHorizonBars"]),
)
