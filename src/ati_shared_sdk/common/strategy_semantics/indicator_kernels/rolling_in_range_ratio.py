"""Rolling fraction of numeric observations inside dynamic bounds."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.rolling_statistics import validate_rolling_window

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="rolling_in_range_ratio",
    version="1.0.0",
    title="Rolling In-Range Ratio",
    title_zh="滚动区间内占比",
    description=(
        "Compute the causal fraction of valid source observations inside dynamic lower and upper bounds. "
        "Bounds may come from the current row or align with each historical observation."
    ),
    description_zh="计算有效样本落在动态上下界内的因果占比；边界可使用当前行或与历史样本逐行对齐。",
    category="statistics",
    aliases=("value_acceptance_ratio", "Value Acceptance Ratio", "区间接受率"),
    input_ports=(
        InputPortDefinition("source", default_ref="bar.close", title="Source", title_zh="源序列"),
        InputPortDefinition("lowerBound", default_ref="bar.low", title="Lower bound", title_zh="下界"),
        InputPortDefinition("upperBound", default_ref="bar.high", title="Upper bound", title_zh="上界"),
    ),
    parameters=(
        ParameterDefinition(
            "window",
            "object",
            {"type": "rolling_bars", "bars": 20},
            control="rolling-window",
            title="Window",
            title_zh="窗口",
        ),
        ParameterDefinition("minimumPeriods", "integer", 20, minimum=1, title="Minimum periods", title_zh="最小样本数"),
        ParameterDefinition("includeCurrent", "boolean", True, title="Include current", title_zh="包含当前行"),
        ParameterDefinition(
            "boundsMode",
            "string",
            "current_bounds",
            enum=("current_bounds", "row_aligned_bounds"),
            title="Bounds mode",
            title_zh="边界模式",
            control="select",
        ),
        ParameterDefinition("lowerInclusive", "boolean", True, title="Include lower bound", title_zh="包含下界"),
        ParameterDefinition("upperInclusive", "boolean", True, title="Include upper bound", title_zh="包含上界"),
    ),
    output_ports=(
        OutputPortDefinition("ratio", default_alias="inRangeRatio", unit="ratio"),
        OutputPortDefinition("matchCount", data_type="series<integer|null>", default_alias="inRangeMatchCount"),
        OutputPortDefinition("sampleCount", data_type="series<integer>", default_alias="inRangeSampleCount", nullable=False),
    ),
)


def _validate(_: Mapping[str, Any], parameters: Mapping[str, Any]) -> None:
    validate_rolling_window(parameters)


def _history(parameters: Mapping[str, Any]) -> HistoryRequirement:
    bars, _, include = validate_rolling_window(parameters)
    return HistoryRequirement.bars(bars + (0 if include else 1))


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


def _inside(
    value: float,
    lower: float,
    upper: float,
    *,
    lower_inclusive: bool,
    upper_inclusive: bool,
) -> bool:
    if lower > upper:
        return False
    lower_match = value >= lower if lower_inclusive else value > lower
    upper_match = value <= upper if upper_inclusive else value < upper
    return lower_match and upper_match


def _batch_compute(context, inputs, parameters):
    del context
    source = numeric_series(inputs["source"])
    lower_bounds = numeric_series(inputs["lowerBound"])
    upper_bounds = numeric_series(inputs["upperBound"])
    if not (len(source) == len(lower_bounds) == len(upper_bounds)):
        raise ValueError("source, lowerBound, and upperBound must have identical row counts.")
    bars, minimum, include = validate_rolling_window(parameters)
    bounds_mode = str(parameters["boundsMode"])
    lower_inclusive = bool(parameters["lowerInclusive"])
    upper_inclusive = bool(parameters["upperInclusive"])
    ratios: list[float | None] = []
    matches: list[int | None] = []
    samples: list[int] = []
    for index in range(len(source)):
        end = index + 1 if include else index
        start = max(0, end - bars)
        matched = 0
        sample_count = 0
        current_lower = lower_bounds[index]
        current_upper = upper_bounds[index]
        for sample_index in range(start, end):
            value = source[sample_index]
            lower = current_lower if bounds_mode == "current_bounds" else lower_bounds[sample_index]
            upper = current_upper if bounds_mode == "current_bounds" else upper_bounds[sample_index]
            if not (_finite(value) and _finite(lower) and _finite(upper)):
                continue
            sample_count += 1
            if _inside(
                float(value),
                float(lower),
                float(upper),
                lower_inclusive=lower_inclusive,
                upper_inclusive=upper_inclusive,
            ):
                matched += 1
        samples.append(sample_count)
        if sample_count < minimum:
            matches.append(None)
            ratios.append(None)
        else:
            matches.append(matched)
            ratios.append(matched / sample_count)
    return {"ratio": ratios, "matchCount": matches, "sampleCount": samples}


def _compute(context, inputs, parameters):
    from .finite_multi_input_replay import compute_finite_multi_input
    bars, _, include = validate_rolling_window(parameters)
    return compute_finite_multi_input(context, inputs, parameters, kernel="rolling_in_range_ratio",
        history=bars + (0 if include else 1), batch=_batch_compute)


KERNEL = CallableIndicatorKernel(DEFINITION, _compute, validate=_validate, required_history=_history)
