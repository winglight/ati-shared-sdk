from __future__ import annotations

from decimal import Decimal, InvalidOperation

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="decimal_scale", version="1.0.0", title="Decimal Scale", title_zh="Decimal 精确缩放",
    description="Multiply a numeric series by an exact decimal and emit decimal strings.", description_zh="使用精确 Decimal 倍数缩放数值并输出十进制字符串。",
    category="statistics", aliases=("decimal_projection",),
    input_ports=(InputPortDefinition(
        "source",
        default_ref="bar.close",
        allowed_refs=("bar.open", "bar.high", "bar.low", "bar.close", "bar.volume"),
    ),),
    parameters=(ParameterDefinition("multiplierDecimal", "string", "1", control="decimal"),),
    output_ports=(OutputPortDefinition("value", data_type="series<decimal-string|null>", default_alias="scaledDecimal"),),
)


def _compute(context, inputs, parameters):
    try:
        multiplier = Decimal(str(parameters["multiplierDecimal"]))
    except InvalidOperation as exc:
        raise ValueError("decimal_scale multiplierDecimal must be a decimal string.") from exc
    result: list[str | None] = []
    for value in numeric_series(inputs["source"]):
        if value is None:
            result.append(None)
            continue
        rendered = format(Decimal(str(value)) * multiplier, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        result.append("0" if rendered in {"", "-0"} else rendered)
    return {"value": result}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
