"""Versioned, explicit binary IVU event adapter. No defaults select research policy.

Consumes one frozen session at a time; raw observations are never accumulated
across sessions. Output contains derived rows only, not a second market cache.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal
from pydantic import Field, model_validator
from .ivu_session_features import (
    Contract,
    Hash,
    SessionSpec,
    MinuteVolumeBar,
    IvuFeatureState,
    DirectionLabelSpec,
    PriceObservation,
    compute_direction_label,
)
from .ml_signal import content_hash

OBJECTIVE_ID = "ivu-rth-tail-direction-v1"
FEATURE_ID = "ivu_rth_open_volume_share"
HORIZON = {"kind": "SESSION_LOCAL_TIME", "timezone": "America/New_York", "exitTime": "15:55"}


class IvuDirectionAdapter(Contract):
    schema_version: Literal["ati.ivu_direction_adapter.v1"] = Field(
        default="ati.ivu_direction_adapter.v1", alias="schemaVersion"
    )
    label_spec: DirectionLabelSpec = Field(alias="labelSpec")
    source_ref: Hash = Field(alias="sourceRef")
    calendar_ref: Hash = Field(alias="calendarRef")
    up_action: Literal["BUY", "SELL", "HOLD"] = Field(alias="upAction")
    down_action: Literal["BUY", "SELL", "HOLD"] = Field(alias="downAction")

    @model_validator(mode="after")
    def supported(self):
        if self.label_spec.zero_return_policy != "EXCLUDE":
            raise ValueError("ivu_flat_class_requires_multiclass_runtime")
        if self.label_spec.price_rule != "ONE_MINUTE_OPEN_PROXY":
            raise ValueError("ivu_executable_event_price_adapter_unavailable")
        if self.up_action == self.down_action:
            raise ValueError("ivu_direction_action_mapping_ambiguous")
        return self


def clock(value):
    t = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("ivu_timezone_required")
    return t.astimezone(timezone.utc)


def _close_source(function):
    from functools import wraps

    @wraps(function)
    def wrapped(bars, **kwargs):
        iterator = iter(bars)
        try:
            yield from function(iterator, **kwargs)
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()

    return wrapped


@_close_source
def event_rows(bars, *, calendar, adapter, symbol):
    """Yield one explicit direction event per complete cash session.

    Bars must include actual availability; no bar-end clock is invented here.
    Source/calendar authenticity is verified by the caller's existing reader.
    Non-target sessions and incomplete samples have explicit exclusion receipts.
    """
    adapter = IvuDirectionAdapter.model_validate(adapter)
    if content_hash({"sessions": calendar}) != adapter.calendar_ref:
        raise ValueError("ivu_calendar_binding_mismatch")
    sessions = [
        SessionSpec(
            symbol=symbol,
            sessionId=c["date"],
            start=c["sessionOpen"],
            end=c["sessionClose"],
            calendarRef=adapter.calendar_ref,
            sourceRef=adapter.source_ref,
        )
        for c in calendar
    ]
    if any(a.end > b.start for a, b in zip(sessions, sessions[1:])):
        raise ValueError("ivu_calendar_order_invalid")
    iterator = iter(bars)
    current = next(iterator, None)
    previous = None
    ordinal = -1
    for session in sessions:
        state = IvuFeatureState(session)
        prices = []
        feature_available = session.window_end
        source_index = None
        while current is not None:
            current = validate_source_bar(current, symbol=symbol)
            t = clock(current["timestamp"])
            if t >= session.end:
                break
            if previous is not None and t <= previous:
                raise ValueError("ivu_source_bar_order_invalid")
            previous = t
            ordinal += 1
            if session.start <= t:
                if (
                    current.get("symbol", symbol) != symbol
                    or current.get("timeframe", "1m") != "1m"
                ):
                    raise ValueError("ivu_source_bar_identity_invalid")
                available = clock(current["availableAt"])
                if available < t + timedelta(minutes=1):
                    raise ValueError("ivu_closed_bar_availability_invalid")
                if t < session.window_end:
                    state.push(
                        MinuteVolumeBar(
                            symbol=symbol,
                            sourceRef=adapter.source_ref,
                            start=t,
                            end=t + timedelta(minutes=1),
                            availableAt=available,
                            volume=current["volume"],
                        )
                    )
                    feature_available = max(feature_available, available)
                    source_index = ordinal
                if session.window_end <= t <= session.exit_time:
                    prices.append(
                        PriceObservation(
                            symbol=symbol,
                            sourceRef=adapter.source_ref,
                            eventTime=t,
                            availableAt=available,
                            price=current["open"],
                            priceRule="ONE_MINUTE_OPEN_PROXY",
                        )
                    )
            current = next(iterator, None)
        decision = feature_available
        feature = state.receipt(decision)
        if feature["status"] != "OK":
            yield {
                "status": "NOT_READY",
                "sessionId": session.session_id,
                "reasonCode": feature["reasonCode"],
            }
            continue
        target = compute_direction_label(
            prices,
            session=session,
            spec=adapter.label_spec,
            decision_time=decision,
            feature_available_at=feature_available,
            fit_cutoff=datetime.max.replace(tzinfo=timezone.utc),
        )
        if target["status"] != "OK":
            yield {
                "status": "NOT_READY",
                "sessionId": session.session_id,
                "reasonCode": target["reasonCode"],
            }
            continue
        entry = next(p for p in prices if p.event_time == clock(target["entryTime"]))
        exit_price = next(p for p in prices if p.event_time == clock(target["exitTime"]))
        yield {
            "status": "OK",
            "sessionId": session.session_id,
            "decisionTime": decision.isoformat(),
            "featureAvailableAt": feature_available.isoformat(),
            "targetAvailableAt": target["targetAvailableAt"],
            "targetStartTime": target["entryTime"],
            "targetEndTime": target["exitTime"],
            "sourceBarIndex": source_index,
            "features": [feature["value"]],
            "label": int(target["label"] == "UP"),
            "directionClass": target["label"],
            "forwardReturn": exit_price.price / entry.price - 1,
            "labelAdapterRef": adapter.ref,
        }
    # Exhaust and validate the reference iterator, including trailing rows.
    while current is not None:
        current = validate_source_bar(current, symbol=symbol)
        t = clock(current["timestamp"])
        if previous is not None and t <= previous:
            raise ValueError("ivu_source_bar_order_invalid")
        previous = t
        current = next(iterator, None)


def validate_event_dataset(dataset, *, adapter):
    adapter = IvuDirectionAdapter.model_validate(adapter)
    if (
        dataset.get("objectiveId") != OBJECTIVE_ID
        or dataset.get("labelAdapterRef") != adapter.ref
        or dataset.get("labelHorizon") != HORIZON
        or dataset.get("labelHorizonBars") is not None
    ):
        raise ValueError("ivu_dataset_label_contract_mismatch")
    for row in dataset["rows"]:
        decision, entry, exit_time, available = map(
            clock,
            (
                row["decisionTime"],
                row["targetStartTime"],
                row["targetEndTime"],
                row["targetAvailableAt"],
            ),
        )
        import math
        from zoneinfo import ZoneInfo

        local = exit_time.astimezone(ZoneInfo(HORIZON["timezone"]))
        expected_entry = decision.replace(second=0, microsecond=0) + timedelta(minutes=1)
        window_end = exit_time - timedelta(minutes=25)
        value = row.get("forwardReturn")
        if (
            entry != expected_entry
            or decision < window_end
            or (decision - window_end).total_seconds()
            > adapter.label_spec.max_data_lateness_seconds
            or type(row.get("label")) is not int
            or type(value) not in (int, float)
            or not math.isfinite(value)
            or value == 0
            or (value > 0) != (row.get("directionClass") == "UP")
            or not decision < entry < exit_time <= available
            or (local.hour, local.minute, local.second, local.microsecond) != (15, 55, 0, 0)
            or decision.astimezone(local.tzinfo).date() != local.date()
            or row.get("labelAdapterRef") != adapter.ref
            or row.get("directionClass") not in {"UP", "DOWN"}
            or row.get("label") != int(row["directionClass"] == "UP")
            or clock(row["featureAvailableAt"]) > decision
        ):
            raise ValueError("ivu_dataset_event_row_invalid")


@_close_source
def feature_receipts(bars, *, calendar, source_ref, symbol):
    """Label-free stream path for preview, publication parity and M13."""
    calendar_ref = content_hash({"sessions": calendar})
    sessions = [
        SessionSpec(
            symbol=symbol,
            sessionId=c["date"],
            start=c["sessionOpen"],
            end=c["sessionClose"],
            calendarRef=calendar_ref,
            sourceRef=source_ref,
        )
        for c in calendar
    ]
    if any(a.end > b.start for a, b in zip(sessions, sessions[1:])):
        raise ValueError("ivu_calendar_order_invalid")
    iterator = iter(bars)
    current = next(iterator, None)
    previous = None
    for session in sessions:
        state = IvuFeatureState(session)
        decision = session.window_end
        while current is not None:
            current = validate_source_bar(current, symbol=symbol)
            t = clock(current["timestamp"])
            if t >= session.end:
                break
            if previous is not None and t <= previous:
                raise ValueError("ivu_source_bar_order_invalid")
            previous = t
            if session.start <= t < session.window_end:
                if (
                    current.get("symbol", symbol) != symbol
                    or current.get("timeframe", "1m") != "1m"
                ):
                    raise ValueError("ivu_source_bar_identity_invalid")
                available = clock(current["availableAt"])
                state.push(
                    MinuteVolumeBar(
                        symbol=symbol,
                        sourceRef=source_ref,
                        start=t,
                        end=t + timedelta(minutes=1),
                        availableAt=available,
                        volume=current["volume"],
                    )
                )
                decision = max(decision, available)
            current = next(iterator, None)
        yield state.receipt(decision)
    while current is not None:
        current = validate_source_bar(current, symbol=symbol)
        t = clock(current["timestamp"])
        if previous is not None and t <= previous:
            raise ValueError("ivu_source_bar_order_invalid")
        previous = t
        current = next(iterator, None)


def validate_source_bar(row, *, symbol):
    """Validate raw evidence before any compatibility normalization."""
    import math

    if row.get("symbol") != symbol or row.get("timeframe") != "1m":
        raise ValueError("ivu_source_bar_identity_invalid")
    start = clock(row["timestamp"])
    if start.second or start.microsecond:
        raise ValueError("ivu_bar_grid_invalid")
    values = [clock(row[k]) for k in ("availableAt", "available_at") if row.get(k) is not None]
    if not values or len(set(values)) != 1:
        raise ValueError("ivu_actual_availability_required")
    if values[0] < start + timedelta(minutes=1):
        raise ValueError("ivu_closed_bar_availability_invalid")
    if row.get("end") is not None and clock(row["end"]) != start + timedelta(minutes=1):
        raise ValueError("ivu_bar_end_invalid")
    if any(
        row[k] is not True for k in ("isClosed", "is_closed", "closed") if row.get(k) is not None
    ):
        raise ValueError("ivu_bar_not_closed")
    for name in ("open", "high", "low", "close", "volume"):
        v = row[name]
        if (
            type(v) not in (int, float)
            or not math.isfinite(v)
            or (v < 0 if name == "volume" else v <= 0)
        ):
            raise ValueError("ivu_source_numeric_invalid")
    if row["high"] < row["low"]:
        raise ValueError("ivu_source_price_range_invalid")
    return {**row, "timestamp": start, "availableAt": values[0]}
