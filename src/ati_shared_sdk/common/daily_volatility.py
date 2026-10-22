"""Pure daily RV materialization, frozen HAR inference and forecast reports.

Callers supply versioned, verified calendar and market snapshots. No IO, fitting,
ML job submission or conversion to trading signals is provided by this module.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field, StrictInt, field_validator, model_validator

from .ml_signal import content_hash
from .ml_forecast import (
    ForecastModel,
    ForecastReceipt,
    Hash,
    Number,
    Session,
    SessionSchedule,
    aware,
)

StrictCount = Annotated[StrictInt, Field(ge=0)]

FEATURE_SPEC = {
    "schemaVersion": "ati.har_features.v1",
    "scales": [1, 5, 22],
    "order": ["intercept", "rv1", "rv5_mean", "rv22_mean"],
    "completeSessionsRequired": 22,
}
LABEL_SPEC = {
    "schemaVersion": "ati.daily_rv.v1",
    "unit": "LOG_RETURN_SQUARED",
    "price": "CLOSE",
    "timeframe": "5m",
    "source": "TRADES",
    "returns": "ADJACENT_INTRA_SESSION_ONLY",
    "missingPolicy": "REJECT_SESSION",
    "rolloverPolicy": "REJECT_MIXED_CONTRACT_SESSION",
    "overnight": "EXCLUDED",
}
FEATURE_REF = content_hash(FEATURE_SPEC)
LABEL_REF = content_hash(LABEL_SPEC)


class ForecastBar(ForecastModel):
    symbol: Literal["MES", "MNQ"]
    contract_id: str = Field(min_length=1, alias="contractId")
    start: datetime
    end: datetime
    available_at: datetime = Field(alias="availableAt")
    close: Number = Field(gt=0)
    closed: Literal[True]
    source: Literal["TRADES"] = "TRADES"
    timeframe: Literal["5m"] = "5m"

    @field_validator("closed", mode="before")
    @classmethod
    def closed_type(cls, v):
        if v is not True:
            raise ValueError("forecast_closed_bar_required")
        return v

    @field_validator("start", "end", "available_at", mode="before")
    @classmethod
    def timestamp_type(cls, v):
        if not isinstance(v, (str, datetime)):
            raise ValueError("forecast_timestamp_type")
        return v

    @model_validator(mode="after")
    def validate_bar(self):
        for t in (self.start, self.end, self.available_at):
            aware(t)
        if self.end - self.start != timedelta(minutes=5) or self.available_at < self.end:
            raise ValueError("forecast_bar_timing_invalid")
        return self


class DailyRV(ForecastModel):
    schema_version: Literal["ati.daily_rv.v1"] = Field(
        default="ati.daily_rv.v1", alias="schemaVersion"
    )
    symbol: Literal["MES", "MNQ"]
    session: Session
    data_version: str = Field(min_length=1, alias="dataVersion")
    data_ref: Hash = Field(alias="dataRef")
    as_of: datetime = Field(alias="asOf")
    expected_bars: StrictCount = Field(alias="expectedBars")
    observed_bars: StrictCount = Field(alias="observedBars")
    status: Literal["OK", "NOT_READY"]
    reason_code: str = Field(alias="reasonCode")
    value: Number | None

    @field_validator("as_of", mode="before")
    @classmethod
    def timestamp_type(cls, v):
        if not isinstance(v, (str, datetime)):
            raise ValueError("forecast_timestamp_type")
        return v

    @model_validator(mode="after")
    def validate_rv(self):
        aware(self.as_of)
        if self.expected_bars != int((self.session.end - self.session.start).total_seconds() / 300):
            raise ValueError("forecast_expected_coverage_invalid")
        if self.status == "OK":
            if (
                self.value is None
                or self.value < 0
                or self.reason_code != "NONE"
                or self.observed_bars != self.expected_bars
                or self.as_of < self.session.end
            ):
                raise ValueError("forecast_daily_rv_invalid")
        elif self.value is not None or self.reason_code == "NONE":
            raise ValueError("forecast_daily_rv_non_ok_invalid")
        return self


def materialize_daily_rv(
    bars: tuple[ForecastBar, ...],
    *,
    symbol: str,
    session: Session,
    as_of: datetime,
    data_version: str,
) -> DailyRV:
    """Strict complete-coverage RV. Never bridge gaps, overnight, or rolls.

    Snapshot rows for this session only are expected. Late/future rows are not
    part of the content-addressed as-of input. Same-session duplicates visible
    at cutoff reject rather than silently selecting an unversioned revision.
    """
    aware(as_of)
    visible = sorted((b for b in bars if b.available_at <= as_of), key=lambda b: b.start)
    expected = int((session.end - session.start).total_seconds() / 300)
    manifest = {
        "dataVersion": data_version,
        "symbol": symbol,
        "session": session.model_dump(mode="json", by_alias=True),
        "bars": [b.model_dump(mode="json", by_alias=True) for b in visible],
    }
    reason = "NONE"
    if any(b.symbol != symbol for b in visible):
        reason = "SYMBOL_MISMATCH"
    elif any(b.start < session.start or b.end > session.end for b in visible):
        reason = "OUTSIDE_SESSION"
    elif len({b.start for b in visible}) != len(visible):
        reason = "DUPLICATE_BAR"
    elif len({b.contract_id for b in visible}) > 1:
        reason = "ROLLOVER_WITHIN_SESSION"
    elif as_of < session.end:
        reason = "SESSION_NOT_CLOSED"
    elif len(visible) != expected:
        reason = "INCOMPLETE_COVERAGE"
    elif any(b.start != session.start + timedelta(minutes=5 * i) for i, b in enumerate(visible)):
        reason = "NONCONTIGUOUS_GRID"
    value = None
    if reason == "NONE":
        # Difference of logs avoids overflow of close_i / close_(i-1).
        value = math.fsum(
            (math.log(b.close) - math.log(a.close)) ** 2 for a, b in zip(visible, visible[1:])
        )
        if not math.isfinite(value):
            reason, value = "NUMERIC_FAILURE", None
    return DailyRV(
        symbol=symbol,
        session=session,
        dataVersion=data_version,
        dataRef=content_hash(manifest),
        asOf=as_of,
        expectedBars=expected,
        observedBars=len(visible),
        status="OK" if reason == "NONE" else "NOT_READY",
        reasonCode=reason,
        value=value,
    )


class HarBundle(ForecastModel):
    schema_version: Literal["ati.har_bundle.v1"] = Field(
        default="ati.har_bundle.v1", alias="schemaVersion"
    )
    symbol: Literal["MES", "MNQ"]
    coefficients: tuple[Number, Number, Number, Number]
    epsilon: Number = Field(gt=0)
    fit_cutoff: datetime = Field(alias="fitCutoff")
    coefficient_source: Literal["EXTERNAL_FROZEN", "SYNTHETIC_FIXTURE"] = Field(
        alias="coefficientSource"
    )
    feature_spec_ref: Literal[FEATURE_REF] = Field(default=FEATURE_REF, alias="featureSpecRef")
    label_spec_ref: Literal[LABEL_REF] = Field(default=LABEL_REF, alias="labelSpecRef")

    @field_validator("fit_cutoff", mode="before")
    @classmethod
    def timestamp_type(cls, v):
        if not isinstance(v, (str, datetime)):
            raise ValueError("forecast_timestamp_type")
        return v

    @model_validator(mode="after")
    def validate_bundle(self):
        aware(self.fit_cutoff)
        try:
            finite = all(math.isfinite(v) for v in self.coefficients)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("forecast_coefficients_nonfinite")
        return self


def forecast_daily_rv(
    history: tuple[DailyRV, ...],
    *,
    schedule: SessionSchedule,
    source_session_id: str,
    bundle: HarBundle,
    decision_time: datetime,
    available_at: datetime,
) -> ForecastReceipt:
    """Infer next-session RV from exactly 22 consecutive calendar sessions.

    This is deterministic inference with caller-supplied frozen coefficients,
    not fitting. No missing day is silently replaced by an older observation.
    """
    aware(decision_time)
    aware(available_at)
    target = schedule.next_after(source_session_id)
    index = [s.session_id for s in schedule.sessions].index(source_session_id)
    source = schedule.sessions[index]
    expected = schedule.sessions[max(0, index - 21) : index + 1]
    # Keep causal prefix only. A future session cannot perturb past output.
    visible = tuple(r for r in history if r.session.end <= source.end and r.as_of <= decision_time)
    by_id = {r.session.session_id: r for r in visible}
    selected = [by_id[s.session_id] for s in expected if s.session_id in by_id]
    reason = "NONE"
    if len(by_id) != len(visible):
        reason = "DUPLICATE_SESSION"
    elif source.end > decision_time:
        reason = "SOURCE_SESSION_NOT_CLOSED"
    elif len(expected) != 22 or len(selected) != 22:
        reason = "INSUFFICIENT_COMPLETE_SESSIONS"
    elif any(r.symbol != bundle.symbol for r in selected):
        reason = "SYMBOL_MISMATCH"
    elif any(r.session != s for r, s in zip(selected, expected)):
        reason = "CALENDAR_SESSION_MISMATCH"
    elif len({r.data_version for r in selected}) != 1:
        reason = "DATA_VERSION_MISMATCH"
    elif any(r.status != "OK" for r in selected):
        reason = "INCOMPLETE_HISTORY"
    raw = value = floor = None
    if reason == "NONE":
        values = [r.value for r in selected]
        x = (
            1.0,
            values[-1],
            math.fsum(v / 5 for v in values[-5:]),
            math.fsum(v / 22 for v in values),
        )
        try:
            raw = math.fsum(b * v for b, v in zip(bundle.coefficients, x))
        except (OverflowError, ValueError):
            raw = float("nan")
        if not math.isfinite(raw):
            reason, raw = "NUMERIC_FAILURE", None
        else:
            value = max(bundle.epsilon, raw)
            floor = raw < bundle.epsilon
    manifest = {
        "calendarRef": schedule.ref,
        "sourceSessionId": source_session_id,
        "dailyRefs": [r.ref for r in selected],
    }
    cutoff = max([source.end] + [r.as_of for r in selected])
    return ForecastReceipt(
        symbol=bundle.symbol,
        sourceSessionId=source_session_id,
        targetSession=target,
        calendarRef=schedule.ref,
        modelBundleRef=bundle.ref,
        dataManifestRef=content_hash(manifest),
        featureSpecRef=FEATURE_REF,
        labelSpecRef=LABEL_REF,
        featureAsOf=source.end,
        informationCutoff=cutoff,
        decisionTime=decision_time,
        availableAt=available_at,
        validUntil=target.start,
        fitCutoff=bundle.fit_cutoff,
        status="OK"
        if reason == "NONE"
        else ("ERROR" if reason == "NUMERIC_FAILURE" else "NOT_READY"),
        reasonCode=reason,
        value=value,
        rawValue=raw,
        epsilon=bundle.epsilon,
        floorApplied=floor,
    )


def forecast_report(receipts: tuple[ForecastReceipt, ...]) -> dict:
    """Historical result presentation only; never call a trading consumer."""
    identities = [(r.symbol, r.source_session_id, r.model_bundle_ref) for r in receipts]
    if len(set(identities)) != len(identities):
        raise ValueError("forecast_duplicate_report_row")
    ok = [r for r in receipts if r.status == "OK"]
    return {
        "schemaVersion": "ati.ml_forecast_report.v1",
        "purpose": "PREDICTION_ONLY",
        "counts": dict(Counter(r.status for r in receipts)),
        "exclusions": dict(Counter(r.reason_code for r in receipts if r.status != "OK")),
        "forecastCount": len(ok),
        "floorAppliedCount": sum(r.floor_applied for r in ok),
        "negativeRawCount": sum(r.raw_value < 0 for r in ok),
        "qualityEvaluation": "NOT_EVALUATED",
        "economicEvaluation": "NOT_APPLICABLE",
        "rows": [r.model_dump(mode="json", by_alias=True) for r in receipts],
    }
