from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.rolling_statistics import session_time_quantile, validate_session_window
from ati_shared_sdk.common.history_requirements import HistoryRequirement, SessionTimeHistoryWindow
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series

DEFINITION = IndicatorDefinition(
    name="session_time_quantile", version="1.0.0", title="Same-Session-Time Quantile", title_zh="同会话时刻分位数",
    description="Quantile across prior sessions in the same exchange-local time bucket.", description_zh="在交易所本地相同时段桶内跨历史会话计算分位数。",
    category="statistics",
    input_ports=(InputPortDefinition("source", default_ref="bar.close"), InputPortDefinition("timestamp", data_type="series<string>", default_ref="bar.timestamp")),
    parameters=(
        ParameterDefinition("window", "object", {"type": "session_time", "sessions": 20, "sessionTimezone": "America/New_York", "bucketMinutes": 5}, control="session-time-window"),
        ParameterDefinition("minimumPeriods", "integer", 10, minimum=1),
        ParameterDefinition("includeCurrent", "boolean", False),
        ParameterDefinition("quantile", "number", 0.95, minimum=0, maximum=1),
        ParameterDefinition("interpolation", "string", "linear", enum=("linear",)),
    ),
    output_ports=(OutputPortDefinition("value", default_alias="sameTimeQuantile"),),
)

def _validate(inputs, parameters): validate_session_window(parameters)
def _history(parameters):
    sessions, minimum, include, _, timezone, bucket_minutes = validate_session_window(parameters)
    return HistoryRequirement(
        calendar_windows=(
            SessionTimeHistoryWindow(
                sessions=sessions,
                session_timezone=timezone,
                bucket_minutes=bucket_minutes,
                include_current=include,
                minimum_comparable_sessions=minimum,
            ),
        )
    )
def _compute(context, inputs, parameters):
    sessions, minimum, include, quantile, timezone, bucket_minutes = validate_session_window(parameters)
    rows = [dict(row) for row in context.rows]
    for index, timestamp in enumerate(inputs["timestamp"]):
        rows[index]["eventTime"] = timestamp
    return {"value": session_time_quantile(numeric_series(inputs["source"]), rows, sessions=sessions, minimum_periods=minimum, include_current=include, quantile=quantile, session_timezone=timezone, bucket_minutes=bucket_minutes, state=context.replay_state)}

KERNEL = CallableIndicatorKernel(DEFINITION, _compute, validate=_validate, required_history=_history)
