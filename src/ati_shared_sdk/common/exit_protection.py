"""Typed, sequential main protection for the shared exit evaluator.

Stages select one reference at a time. They never place orders themselves;
their candidate competes with protection floors in the existing EE arbiter.
Only explicitly completed bars can enter the persisted reference history.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProtectionModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", allow_inf_nan=False)


class ImpulseCondition(ProtectionModel):
    min_range_atr: float = Field(default=1.5, alias="minRangeAtr", gt=0)
    min_close_location: float = Field(default=0.75, alias="minCloseLocation", gt=0, le=1)
    min_volume_multiple: float | None = Field(default=None, alias="minVolumeMultiple", gt=0)


class ProtectionActivation(ProtectionModel):
    metric: Literal["profit_r", "mfe_r"] = "profit_r"
    threshold: float = Field(default=0, ge=0)
    minimum_bars: int = Field(default=0, alias="minimumBars", ge=0)
    impulse: ImpulseCondition | None = None


class ProtectionReference(ProtectionModel):
    mode: Literal["fixed_points", "percent", "atr", "bar_retrace", "structure", "mfe_retrace"]
    distance: float | None = Field(default=None, gt=0)
    fraction: float | None = Field(default=None, gt=0, lt=1)
    buffer_atr: float = Field(default=0, alias="bufferAtr", ge=0)
    confirmation_bars: int | None = Field(default=None, alias="confirmationBars", ge=1, le=50)
    impulse: ImpulseCondition | None = None

    @model_validator(mode="after")
    def check_reference(self) -> "ProtectionReference":
        distance_mode = self.mode in {"fixed_points", "percent", "atr"}
        fraction_mode = self.mode in {"bar_retrace", "mfe_retrace"}
        if distance_mode != (self.distance is not None):
            raise ValueError("distance is required only for fixed_points, percent or atr")
        if self.mode == "percent" and self.distance is not None and self.distance >= 100:
            raise ValueError("percentage distance must be less than 100")
        if fraction_mode != (self.fraction is not None):
            raise ValueError("fraction is required only for bar_retrace or mfe_retrace")
        if (self.mode == "structure") != (self.confirmation_bars is not None):
            raise ValueError("confirmationBars is required only for structure")
        if self.impulse is not None and self.mode != "bar_retrace":
            raise ValueError("reference impulse filter is only valid for bar_retrace")
        return self


class ProtectionStage(ProtectionModel):
    stage_id: str = Field(alias="stageId", min_length=1)
    activation: ProtectionActivation
    reference: ProtectionReference
    update_on: Literal["on_bar_close", "on_price_update"] = Field(
        default="on_bar_close", alias="updateOn"
    )

    @model_validator(mode="after")
    def check_update_timing(self) -> "ProtectionStage":
        needs_bar = (
            self.reference.mode in {"bar_retrace", "structure"}
            or self.activation.impulse is not None
        )
        if needs_bar and self.update_on != "on_bar_close":
            raise ValueError("bar references and impulse activation require on_bar_close")
        return self


class MainProtectionPlan(ProtectionModel):
    stages: list[ProtectionStage] = Field(min_length=1, max_length=12)
    atr_period: int = Field(default=14, alias="atrPeriod", ge=1, le=500)

    @model_validator(mode="before")
    @classmethod
    def move_legacy_update_timing_to_stages(cls, value: Any) -> Any:
        if not isinstance(value, dict) or "updateOn" not in value:
            return value
        result = dict(value)
        timing = result.pop("updateOn")
        result["stages"] = [
            {**stage, "updateOn": stage.get("updateOn", timing)} if isinstance(stage, dict) else stage
            for stage in result.get("stages", [])
        ]
        return result

    @model_validator(mode="after")
    def check_stages(self) -> "MainProtectionPlan":
        ids = [stage.stage_id for stage in self.stages]
        if len(set(ids)) != len(ids):
            raise ValueError("protection stageId must be unique")
        for index, stage in enumerate(self.stages):
            if index:
                previous = self.stages[index - 1].activation
                if stage.activation.metric == previous.metric and stage.activation.threshold < previous.threshold:
                    raise ValueError("successive activation thresholds must not decrease")
                if stage.activation.minimum_bars < previous.minimum_bars:
                    raise ValueError("successive minimumBars must not decrease")
        return self


class ProtectionBar(ProtectionModel):
    key: str = Field(min_length=1)
    open: float
    high: float
    low: float
    close: float
    atr: float | None = Field(default=None, gt=0)
    volume: float | None = Field(default=None, ge=0)
    average_volume: float | None = Field(default=None, alias="averageVolume", gt=0)

    @model_validator(mode="after")
    def check_ohlc(self) -> "ProtectionBar":
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("completed protection bar must have consistent OHLC")
        return self


class MainProtectionState(ProtectionModel):
    stage_index: int = Field(default=-1, alias="stageIndex", ge=-1)
    stage_id: str | None = Field(default=None, alias="stageId")
    bars: list[ProtectionBar] = Field(default_factory=list, max_length=101)
    last_bar_key: str | None = Field(default=None, alias="lastBarKey")
    candidate_price: float | None = Field(default=None, alias="candidatePrice")


def _is_impulse(bar: ProtectionBar | None, condition: ImpulseCondition, side: str) -> bool:
    if bar is None or bar.atr is None:
        return False
    span = bar.high - bar.low
    if span <= 0 or span < bar.atr * condition.min_range_atr:
        return False
    favorable = bar.close > bar.open if side == "long" else bar.close < bar.open
    close_location = (bar.close - bar.low) / span if side == "long" else (bar.high - bar.close) / span
    if not favorable or close_location < condition.min_close_location:
        return False
    if condition.min_volume_multiple is not None:
        if bar.volume is None or bar.average_volume is None:
            return False
        if bar.volume < bar.average_volume * condition.min_volume_multiple:
            return False
    return True


def advance_main_protection(
    plan: MainProtectionPlan,
    state: MainProtectionState,
    *,
    side: Literal["long", "short"],
    entry_price: float,
    profit_r: float,
    mfe_r: float,
    mfe_points: float,
    watermark: float,
    holding_bars: int,
    atr: float | None,
    completed_bar: ProtectionBar | None,
    bar_due: bool,
) -> float | None:
    """Advance only when the successor's condition *and reference* are available.

    The caller evaluates existing protection before using this next-event
    candidate. Returned values are thresholds, never assumed fill prices.
    """
    if state.stage_index >= len(plan.stages):
        raise ValueError("persisted protection stage is not in the frozen plan")
    if state.stage_index >= 0 and state.stage_id != plan.stages[state.stage_index].stage_id:
        raise ValueError("persisted protection stage identity does not match the frozen plan")
    if completed_bar is not None and completed_bar.key != state.last_bar_key:
        state.bars.append(completed_bar)
        state.bars = state.bars[-101:]
        state.last_bar_key = completed_bar.key
    sign = 1 if side == "long" else -1

    def reference_price(reference: ProtectionReference) -> float | None:
        if reference.buffer_atr and (atr is None or atr <= 0):
            return None
        buffer = reference.buffer_atr * (atr or 0)
        if reference.mode == "fixed_points":
            value = watermark - sign * reference.distance
        elif reference.mode == "percent":
            value = watermark - sign * abs(watermark) * reference.distance / 100
        elif reference.mode == "atr":
            if atr is None or atr <= 0:
                return None
            value = watermark - sign * atr * reference.distance
        elif reference.mode == "mfe_retrace":
            value = entry_price + sign * mfe_points * (1 - reference.fraction)
        elif reference.mode == "bar_retrace":
            if completed_bar is None:
                return None
            if reference.impulse is not None and not _is_impulse(completed_bar, reference.impulse, side):
                return None
            span = completed_bar.high - completed_bar.low
            value = (
                completed_bar.high - span * reference.fraction
                if side == "long" else completed_bar.low + span * reference.fraction
            )
        else:
            width = reference.confirmation_bars
            value = None
            for index in range(width, len(state.bars) - width):
                center = state.bars[index]
                neighbors = state.bars[index - width:index] + state.bars[index + 1:index + width + 1]
                if side == "long" and all(center.low < item.low for item in neighbors):
                    value = center.low
                elif side == "short" and all(center.high > item.high for item in neighbors):
                    value = center.high
            if value is None:
                return None
        return value - sign * buffer

    for index in range(state.stage_index + 1, len(plan.stages)):
        stage = plan.stages[index]
        if stage.update_on == "on_bar_close" and not bar_due:
            break
        activation = stage.activation
        metric = profit_r if activation.metric == "profit_r" else mfe_r
        if metric < activation.threshold or holding_bars < activation.minimum_bars:
            break
        if activation.impulse is not None and not _is_impulse(completed_bar, activation.impulse, side):
            break
        candidate = reference_price(stage.reference)
        if candidate is None:
            break
        state.stage_index = index
        state.stage_id = stage.stage_id
    if state.stage_index < 0:
        return None
    active_stage = plan.stages[state.stage_index]
    candidate = (
        reference_price(active_stage.reference)
        if active_stage.update_on == "on_price_update" or bar_due else None
    )
    if candidate is not None:
        previous = state.candidate_price
        state.candidate_price = (
            candidate if previous is None
            else max(previous, candidate) if side == "long"
            else min(previous, candidate)
        )
    return state.candidate_price
