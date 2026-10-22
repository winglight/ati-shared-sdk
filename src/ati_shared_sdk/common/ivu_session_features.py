"""Deterministic IVU feature and tail-direction label contracts, never signals.

Pure bounded computation only: no market IO, training, probability conversion,
orders or research scheduling. Callers must authenticate the frozen calendar and
source manifest; hashes bind provenance but do not authenticate it themselves.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Annotated, Iterable, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .ml_signal import content_hash

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
NY = ZoneInfo("America/New_York")


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("ivu_timezone_required")
    return value.astimezone(timezone.utc)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("*", mode="before")
    @classmethod
    def finite(cls, value):
        if type(value) in (float, int):
            try:
                valid = math.isfinite(value)
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("ivu_nonfinite_number")
        return value

    @property
    def ref(self) -> str:
        return content_hash(self.model_dump(mode="json", by_alias=True))


class SessionSpec(Contract):
    schema_version: Literal["ati.ivu_session_spec.v1"] = Field(
        default="ati.ivu_session_spec.v1", alias="schemaVersion"
    )
    symbol: Literal["SPY", "QQQ"]
    session_id: str = Field(alias="sessionId")
    start: datetime
    end: datetime
    calendar_ref: Hash = Field(alias="calendarRef")
    source_ref: Hash = Field(alias="sourceRef")

    @field_validator("start", "end", mode="before")
    @classmethod
    def timestamp_type(cls, value):
        if not isinstance(value, (str, datetime)):
            raise ValueError("ivu_timestamp_type")
        return value

    @model_validator(mode="after")
    def boundaries(self):
        start, end = _aware(self.start).astimezone(NY), _aware(self.end).astimezone(NY)
        if (
            start.date() != end.date()
            or self.session_id != start.date().isoformat()
            or (start.hour, start.minute, start.second, start.microsecond) != (9, 30, 0, 0)
            or (end.hour, end.minute, end.second, end.microsecond)
            not in ((13, 0, 0, 0), (16, 0, 0, 0))
        ):
            raise ValueError("ivu_cash_session_boundary_invalid")
        return self

    @property
    def window_end(self) -> datetime:
        return self.start + timedelta(hours=6)

    @property
    def exit_time(self) -> datetime:
        return self.start + timedelta(hours=6, minutes=25)


class MinuteVolumeBar(Contract):
    symbol: Literal["SPY", "QQQ"]
    source_ref: Hash = Field(alias="sourceRef")
    start: datetime
    end: datetime
    available_at: datetime = Field(alias="availableAt")
    volume: Annotated[float, Field(strict=True, ge=0)]

    @field_validator("start", "end", "available_at", mode="before")
    @classmethod
    def timestamp_type(cls, value):
        if not isinstance(value, (str, datetime)):
            raise ValueError("ivu_timestamp_type")
        return value

    @model_validator(mode="after")
    def clocks(self):
        start, end, available = map(_aware, (self.start, self.end, self.available_at))
        if end - start != timedelta(minutes=1) or available < end:
            raise ValueError("ivu_bar_clock_invalid")
        return self


class IvuFeatureState:
    """One session, one immutable source revision; survives arbitrary page cuts.

    Feed validated bars in strictly increasing event time. Rebuild with the same
    source snapshot for a later decision; never amend an already issued receipt.
    Only 360 timestamps and volumes are retained, irrespective of input length.
    """

    def __init__(self, spec: SessionSpec):
        self.spec = spec
        self._bars: dict[int, MinuteVolumeBar] = {}
        self._last: datetime | None = None
        self._error: str | None = None

    def push(self, bar: MinuteVolumeBar) -> None:
        if self._error:
            return
        if not self.spec.start <= bar.start < self.spec.window_end:
            return  # Outside-window perturbations cannot change this feature.
        if bar.symbol != self.spec.symbol or bar.source_ref != self.spec.source_ref:
            self._error = "SOURCE_BINDING_MISMATCH"
            return
        offset = (bar.start - self.spec.start).total_seconds()
        if offset % 60:
            self._error = "BAR_GRID_INVALID"
            return
        index = int(offset / 60)
        if index in self._bars:
            self._error = "DUPLICATE_BAR"
        elif self._last is not None and bar.start < self._last:
            self._error = "BAR_ORDER_INVALID"
        else:
            self._bars[index] = bar
            self._last = bar.start

    def receipt(self, decision_time: datetime) -> dict:
        decision = _aware(decision_time)
        out = {
            "schemaVersion": "ati.ivu_feature.v1",
            "featureId": "ivu_rth_open_volume_share",
            "sessionSpecRef": self.spec.ref,
            "symbol": self.spec.symbol,
            "sessionId": self.spec.session_id,
            "sourceRef": self.spec.source_ref,
            "calendarRef": self.spec.calendar_ref,
            "decisionTime": decision.isoformat(),
            "status": "NOT_READY",
            "reasonCode": "UNKNOWN",
            "value": None,
            "featureAvailableAt": None,
            "tradingAuthority": "NONE",
        }

        def fail(reason):
            return {**out, "reasonCode": reason}

        if self.spec.end <= self.spec.window_end:
            return fail("SESSION_WINDOW_UNAVAILABLE")
        if decision < self.spec.window_end:
            return fail("WINDOW_NOT_CLOSED")
        if decision >= self.spec.exit_time:
            return fail("ENTRY_WINDOW_EXPIRED")
        if self._error:
            return fail(self._error)
        if len(self._bars) != 360:
            return fail("MISSING_BAR")
        bars = [self._bars[i] for i in range(360)]
        available = max(b.available_at for b in bars)
        if available > decision:
            return fail("DATA_NOT_AVAILABLE")
        try:
            denominator = math.fsum(b.volume for b in bars)
            numerator = math.fsum(b.volume for b in bars[:30])
        except OverflowError:
            return fail("INVALID_VOLUME_SUM")
        if not math.isfinite(denominator):
            return fail("INVALID_VOLUME_SUM")
        if denominator == 0:
            return fail("ZERO_DENOMINATOR")
        return {
            **out,
            "status": "OK",
            "reasonCode": "FEATURE_ONLY_NO_SIGNAL",
            "value": numerator / denominator,
            "numerator": numerator,
            "denominator": denominator,
            "featureAvailableAt": _aware(available).isoformat(),
        }


def compute_ivu_feature(
    bars: Iterable[MinuteVolumeBar], *, spec: SessionSpec, decision_time: datetime
) -> dict:
    state = IvuFeatureState(spec)
    for bar in bars:
        state.push(bar)
    return state.receipt(decision_time)


class DirectionLabelSpec(Contract):
    schema_version: Literal["ati.ivu_direction_label_spec.v1"] = Field(
        default="ati.ivu_direction_label_spec.v1", alias="schemaVersion"
    )
    objective_kind: Literal["TAIL_PRICE_DIRECTION"] = Field(
        default="TAIL_PRICE_DIRECTION", alias="objectiveKind"
    )
    price_rule: Literal["ONE_MINUTE_OPEN_PROXY", "EXECUTABLE_EVENT"] = Field(alias="priceRule")
    zero_return_policy: Literal["FLAT_CLASS", "EXCLUDE"] = Field(alias="zeroReturnPolicy")
    max_data_lateness_seconds: Annotated[int, Field(strict=True, ge=0)] = Field(
        alias="maxDataLatenessSeconds"
    )
    # These fields intentionally have no defaults. No research values are chosen.


class PriceObservation(Contract):
    symbol: Literal["SPY", "QQQ"]
    source_ref: Hash = Field(alias="sourceRef")
    event_time: datetime = Field(alias="eventTime")
    available_at: datetime = Field(alias="availableAt")
    price: Annotated[float, Field(strict=True, gt=0)]
    price_rule: Literal["ONE_MINUTE_OPEN_PROXY", "EXECUTABLE_EVENT"] = Field(alias="priceRule")

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def timestamp_type(cls, value):
        if not isinstance(value, (str, datetime)):
            raise ValueError("ivu_timestamp_type")
        return value

    @model_validator(mode="after")
    def clocks(self):
        event, available = _aware(self.event_time), _aware(self.available_at)
        if available < event:
            raise ValueError("ivu_price_clock_invalid")
        if self.price_rule == "ONE_MINUTE_OPEN_PROXY" and (event.second or event.microsecond):
            raise ValueError("ivu_price_grid_invalid")
        return self


def compute_direction_label(
    observations: Iterable[PriceObservation],
    *,
    session: SessionSpec,
    spec: DirectionLabelSpec | None,
    decision_time: datetime,
    feature_available_at: datetime,
    fit_cutoff: datetime,
) -> dict:
    """Label only, from a complete frozen price-observation interval.

    Callers attest source completeness; sparse prices cannot prove 'next event'.
    The output carries actual target bounds, not a fabricated fixed bar horizon.
    No model fit is performed. A missing spec returns NOT_READY.
    """
    decision, feature_available, cutoff = map(
        _aware, (decision_time, feature_available_at, fit_cutoff)
    )
    out = {
        "schemaVersion": "ati.ivu_direction_label.v1",
        "objectiveKind": "TAIL_PRICE_DIRECTION",
        "status": "NOT_READY",
        "reasonCode": "LABEL_SPEC_NOT_FROZEN",
        "label": None,
        "targetAvailableAt": None,
        "sessionSpecRef": session.ref,
        "labelSpecRef": spec.ref if spec else None,
        "tradingAuthority": "NONE",
    }

    def fail(reason):
        return {**out, "reasonCode": reason}

    if spec is None:
        return out
    if session.end <= session.window_end:
        return fail("SESSION_WINDOW_UNAVAILABLE")
    if not session.window_end <= feature_available <= decision < session.exit_time:
        return fail("FEATURE_DECISION_CLOCK_INVALID")
    if (decision - session.window_end).total_seconds() > spec.max_data_lateness_seconds:
        return fail("DATA_LATENESS_EXCEEDED")
    if spec.price_rule != "ONE_MINUTE_OPEN_PROXY":
        return fail("PRICE_RULE_NOT_IMPLEMENTED")
    entry = exit_price = None
    target_available = decision
    last = None
    expected = decision.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for observation in observations:
        if not decision < observation.event_time <= session.exit_time:
            continue
        if (
            observation.symbol != session.symbol
            or observation.source_ref != session.source_ref
            or observation.price_rule != spec.price_rule
        ):
            return fail("PRICE_BINDING_MISMATCH")
        if last is not None and observation.event_time <= last:
            return fail("PRICE_ORDER_OR_DUPLICATE")
        if observation.event_time != expected:
            return fail("PRICE_GRID_INCOMPLETE")
        target_available = max(target_available, observation.available_at)
        expected += timedelta(minutes=1)
        last = observation.event_time
        if observation.event_time < session.exit_time and entry is None:
            entry = observation
        if observation.event_time == session.exit_time:
            exit_price = observation
    if entry is None or exit_price is None:
        return fail("TARGET_PRICE_UNAVAILABLE")
    if target_available > cutoff:
        return fail("LABEL_NOT_AVAILABLE_AT_FIT_CUTOFF")
    if entry.price == exit_price.price and spec.zero_return_policy == "EXCLUDE":
        return fail("ZERO_RETURN_EXCLUDED")
    label = (
        "UP"
        if exit_price.price > entry.price
        else "DOWN"
        if exit_price.price < entry.price
        else "FLAT"
    )
    return {
        **out,
        "status": "OK",
        "reasonCode": "DIRECTION_LABEL_ONLY",
        "label": label,
        "entryTime": _aware(entry.event_time).isoformat(),
        "exitTime": _aware(exit_price.event_time).isoformat(),
        "targetAvailableAt": _aware(target_available).isoformat(),
    }
