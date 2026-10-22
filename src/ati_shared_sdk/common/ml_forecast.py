"""Independent, non-trading daily realized-variance forecast artifacts.

No signal conversion, fitting, scheduling, market IO or order authority lives here.
Calendar completeness/authenticity is the caller's responsibility; its exact
versioned schedule is bound into every result rather than inferred from weekdays.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from .ml_signal import content_hash

FORECAST_CONTRACT_REF = content_hash(
    {
        "schemaVersion": "ati.ml_forecast_contract.v1",
        "receiptSchema": "ati.ml_forecast.v1",
        "forecastType": "REALIZED_VARIANCE",
        "unit": "LOG_RETURN_SQUARED",
        "horizon": "NEXT_TRADING_SESSION",
        "publication": "STRICTLY_BEFORE_TARGET_OPEN",
        "floorProvenance": "RAW_VALUE_EPSILON_FLOOR_APPLIED",
        "tradingAuthority": "NONE",
    }
)

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Number = StrictFloat | StrictInt


class ForecastModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("*", mode="before")
    @classmethod
    def reject_nonfinite(cls, value):
        if type(value) in (int, float):
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError("forecast_nonfinite_number")
        return value

    @property
    def ref(self) -> str:
        return content_hash(self.model_dump(mode="json", by_alias=True))


def aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("forecast_timezone_required")
    return value.astimezone(timezone.utc)


class Session(ForecastModel):
    session_id: str = Field(min_length=1, alias="sessionId")
    start: datetime
    end: datetime

    @field_validator("start", "end", mode="before")
    @classmethod
    def timestamp_type(cls, v):
        if not isinstance(v, (str, datetime)):
            raise ValueError("forecast_timestamp_type")
        return v

    @model_validator(mode="after")
    def validate_session(self):
        start, end = aware(self.start), aware(self.end)
        duration = (end - start).total_seconds()
        local_start, local_end = (
            start.astimezone(ZoneInfo("America/New_York")),
            end.astimezone(ZoneInfo("America/New_York")),
        )
        if (
            local_start.date() != local_end.date()
            or self.session_id != local_start.date().isoformat()
            or (local_start.hour, local_start.minute, local_start.second, local_start.microsecond)
            != (9, 30, 0, 0)
            or (local_end.hour, local_end.minute, local_end.second, local_end.microsecond)
            not in ((13, 0, 0, 0), (16, 0, 0, 0))
        ):
            raise ValueError("forecast_cash_session_boundary_invalid")
        if duration < 600 or duration > 86400 or duration % 300:
            raise ValueError("forecast_session_5m_grid_invalid")
        return self


class SessionSchedule(ForecastModel):
    schema_version: Literal["ati.ml_forecast_schedule.v1"] = Field(
        default="ati.ml_forecast_schedule.v1", alias="schemaVersion"
    )
    calendar_version: str = Field(min_length=1, alias="calendarVersion")
    session_policy: Literal["US_CASH_RTH"] = Field(default="US_CASH_RTH", alias="sessionPolicy")
    timezone: Literal["America/New_York"] = "America/New_York"
    sessions: tuple[Session, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def validate_schedule(self):
        if len({s.session_id for s in self.sessions}) != len(self.sessions):
            raise ValueError("forecast_duplicate_session")
        if any(a.end >= b.start for a, b in zip(self.sessions, self.sessions[1:])):
            raise ValueError("forecast_session_order_invalid")
        return self

    def next_after(self, session_id: str) -> Session:
        ids = [s.session_id for s in self.sessions]
        if session_id not in ids or ids.index(session_id) + 1 == len(ids):
            raise ValueError("forecast_next_session_unavailable")
        return self.sessions[ids.index(session_id) + 1]


class ForecastReceipt(ForecastModel):
    schema_version: Literal["ati.ml_forecast.v1"] = Field(
        default="ati.ml_forecast.v1", alias="schemaVersion"
    )
    forecast_contract_ref: Literal[FORECAST_CONTRACT_REF] = Field(
        default=FORECAST_CONTRACT_REF, alias="forecastContractRef"
    )
    forecast_type: Literal["REALIZED_VARIANCE"] = Field(
        default="REALIZED_VARIANCE", alias="forecastType"
    )
    unit: Literal["LOG_RETURN_SQUARED"] = "LOG_RETURN_SQUARED"
    horizon: Literal["NEXT_TRADING_SESSION"] = "NEXT_TRADING_SESSION"
    symbol: Literal["MES", "MNQ"]
    input_timeframe: Literal["5m"] = Field(default="5m", alias="inputTimeframe")
    session_policy: Literal["US_CASH_RTH"] = Field(default="US_CASH_RTH", alias="sessionPolicy")
    source_session_id: str = Field(min_length=1, alias="sourceSessionId")
    target_session: Session = Field(alias="targetSession")
    calendar_ref: Hash = Field(alias="calendarRef")
    model_bundle_ref: Hash = Field(alias="modelBundleRef")
    data_manifest_ref: Hash = Field(alias="dataManifestRef")
    feature_spec_ref: Hash = Field(alias="featureSpecRef")
    label_spec_ref: Hash = Field(alias="labelSpecRef")
    feature_as_of: datetime = Field(alias="featureAsOf")
    information_cutoff: datetime = Field(alias="informationCutoff")
    decision_time: datetime = Field(alias="decisionTime")
    available_at: datetime = Field(alias="availableAt")
    valid_until: datetime = Field(alias="validUntil")
    fit_cutoff: datetime = Field(alias="fitCutoff")
    status: Literal["OK", "NOT_READY", "ABSTAIN", "ERROR"]
    reason_code: str = Field(min_length=1, alias="reasonCode")
    value: Number | None = None
    raw_value: Number | None = Field(default=None, alias="rawValue")
    epsilon: Number = Field(gt=0)
    floor_applied: bool | None = Field(default=None, alias="floorApplied", strict=True)

    @field_validator(
        "feature_as_of",
        "information_cutoff",
        "decision_time",
        "available_at",
        "valid_until",
        "fit_cutoff",
        mode="before",
    )
    @classmethod
    def timestamp_type(cls, v):
        if not isinstance(v, (str, datetime)):
            raise ValueError("forecast_timestamp_type")
        return v

    @model_validator(mode="after")
    def validate_receipt(self):
        for name in (
            "feature_as_of",
            "information_cutoff",
            "decision_time",
            "available_at",
            "valid_until",
            "fit_cutoff",
        ):
            aware(getattr(self, name))
        if not (
            self.fit_cutoff
            <= self.information_cutoff
            <= self.decision_time
            <= self.available_at
            < self.target_session.start
        ):
            raise ValueError("forecast_publication_or_causality_invalid")
        if not (
            self.feature_as_of <= self.information_cutoff
            and self.available_at < self.valid_until <= self.target_session.start
        ):
            raise ValueError("forecast_expiry_or_feature_time_invalid")
        if self.status == "OK":
            if (
                self.reason_code != "NONE"
                or self.value is None
                or self.raw_value is None
                or self.floor_applied is None
            ):
                raise ValueError("forecast_ok_payload_required")
            if self.value != max(self.epsilon, self.raw_value) or self.floor_applied != (
                self.raw_value < self.epsilon
            ):
                raise ValueError("forecast_floor_provenance_invalid")
        elif self.reason_code == "NONE" or any(
            v is not None for v in (self.value, self.raw_value, self.floor_applied)
        ):
            raise ValueError("forecast_non_ok_requires_null")
        return self


def validate_forecast_context(
    receipt: ForecastReceipt,
    *,
    schedule: SessionSchedule,
    symbol: str,
    model_bundle_ref: str,
    now: datetime,
) -> None:
    """Check binding and new-consumption expiry; historical reports do not call it."""
    if receipt.symbol != symbol or receipt.model_bundle_ref != model_bundle_ref:
        raise ValueError("forecast_context_mismatch")
    if receipt.calendar_ref != schedule.ref or receipt.target_session != schedule.next_after(
        receipt.source_session_id
    ):
        raise ValueError("forecast_calendar_or_target_mismatch")
    source = next(s for s in schedule.sessions if s.session_id == receipt.source_session_id)
    if receipt.feature_as_of != source.end:
        raise ValueError("forecast_source_feature_time_mismatch")
    if not receipt.available_at <= aware(now) < receipt.valid_until:
        raise ValueError("forecast_stale_or_unavailable")
