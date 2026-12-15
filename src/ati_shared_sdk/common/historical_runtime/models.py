"""Validated historical execution models shared by Cloud and local adapters.

The original class names preserve persisted Cloud/OpenAPI schema titles. Neutral
Historical aliases point to the exact same classes; no consumer redefines defaults,
fill modes, fee configuration, validation or legacy holding-limit migration.
"""
from __future__ import annotations

from ati_shared_sdk.common.source_execution_fees import SourceExecutionFeeOverride

import math
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator, model_serializer
from zoneinfo import ZoneInfo
from ati_shared_sdk.common.strategy_execution import StrategyEntryGeometry, StrategyEntryPriceBounds, StrategySessionClose, StrategyEntryCountLimit
from ati_shared_sdk.common.workflow_timeframes import workflow_timeframe_seconds
from ati_shared_sdk.common.next_open_schedule import StrategyNextOpenPolicy
from .entry_capacity import HistoricalEntryCapacitySpec
from ati_shared_sdk.common.source_session_entry_budget import StrategySessionEntryPolicy

class StudioBacktestSlippageModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: str = "fixed_ticks"
    ticks: float = Field(default=0.0, ge=0)
    tick_size: float = Field(default=0.25, gt=0, alias="tickSize")

class StudioBacktestFillModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: Literal["next_bar_open", "bar_close"] = "next_bar_open"
    sameOpenReentry: StrictBool | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_reentry_absence(self, handler):
        result = handler(self)
        if self.sameOpenReentry is None:
            result.pop("sameOpenReentry", None)
        return result

class ResearchObservedBarPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal["research-observed-bar-days.v1"]
    timezone: str
    flatTime: str | None = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d:00$")

    @model_validator(mode="after")
    def valid_zone(self):
        try:
            ZoneInfo(self.timezone)
        except (KeyError, ValueError) as exc:
            raise ValueError("observed bar policy requires a valid IANA timezone") from exc
        return self


class DailyExecutionClockConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal["daily-execution-clock.v1"]
    ownerRef: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
    sourceVersionId: str = Field(min_length=1, max_length=256)


from ati_shared_sdk.common.source_execution_contract import SourceExecutionContract, SourceExecutionHistoryBinding
from ati_shared_sdk.common.source_scoring import SourceScoringContract
from ati_shared_sdk.common.source_selection_binding import SourceSelectionBinding


class StudioBacktestExecutionConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")
    sourceExecutionFeeOverride: SourceExecutionFeeOverride | None = None
    sourceExecutionContract: SourceExecutionContract | None = None
    sourceExecutionHistoryBinding: SourceExecutionHistoryBinding | None = None
    sourceScoringContract: SourceScoringContract | None = None
    sourceSelectionBinding: SourceSelectionBinding | None = None
    dailyExecutionClock: DailyExecutionClockConfig | None = None
    researchObservedBarPolicy: ResearchObservedBarPolicy | None = None
    strategyEntryGeometry: StrategyEntryGeometry | None = None
    strategyEntryPriceBounds: StrategyEntryPriceBounds | None = None
    strategySessionClose: StrategySessionClose | None = None
    strategyEntryCountLimit: StrategyEntryCountLimit | None = None
    strategySessionEntryLimit: StrategySessionEntryPolicy | None = None
    strategyNextOpenSchedule: StrategyNextOpenPolicy | None = None
    cashSessionHold: Literal["next_cash_close_next_open.v1"] | None = None
    entryCapacitySpec: HistoricalEntryCapacitySpec | None = None
    sharedAccountReplay: StrictBool | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_policy_absence(self, handler):
        result = handler(self)
        for key in ("sourceExecutionFeeOverride", "sourceExecutionContract", "sourceExecutionHistoryBinding", "sourceScoringContract", "sourceSelectionBinding", "strategyEntryGeometry", "dailyExecutionClock", "researchObservedBarPolicy", "strategyEntryPriceBounds", "strategySessionClose", "strategyEntryCountLimit", "strategySessionEntryLimit", "strategyNextOpenSchedule", "entryCapacitySpec", "cashSessionHold"):
            if getattr(self, key) is None:
                result.pop(key, None)
        if self.sharedAccountReplay is None:
            result.pop("sharedAccountReplay", None)
        return result

    marketSession: Literal["RTH", "ETH", "CRYPTO_24X7"] | None = Field(
        default=None,
        description="Explicit session selection for calendar-backed Risk. ETH requires an authoritative supported profile.",
    )
    noOvernightSessionWindows: list[dict[str, Any]] | None = Field(
        default=None, description="Frozen source-calendar sessions, with a symbol on every row.",
    )
    noOvernightSessionProfile: dict[str, Any] | None = Field(
        default=None, description="Frozen selected-session, source identity and exact coverage evidence.",
    )

    initial_cash: float = Field(default=100000.0, alias="initialCash")
    default_quantity: float = Field(default=1.0, alias="defaultQuantity")
    currency: str = "USD"
    commission_model: str = Field(default="none", alias="commissionModel")
    fee_profile_id: str | None = Field(default=None, alias="feeProfileId")
    cost_profile_id: str | None = Field(default=None, alias="costProfileId")
    fill_profile_id: str | None = Field(default=None, alias="fillProfileId")
    execution_profile_id: str | None = Field(default=None, alias="executionProfileId")
    commission_per_contract: float | None = Field(default=None, alias="commissionPerContract")
    slippage_model: StudioBacktestSlippageModel = Field(
        default_factory=StudioBacktestSlippageModel,
        alias="slippageModel",
    )
    fill_model: StudioBacktestFillModel = Field(default_factory=StudioBacktestFillModel, alias="fillModel")
    allow_pyramiding: bool = Field(default=False, alias="allowPyramiding")
    flatten_at_end: bool = Field(default=True, alias="flattenAtEnd")
    max_holding_bars: int = Field(
        default=0, ge=0, alias="maxHoldingBars",
        description="Maximum number of complete primary bars to hold; 0 disables the task holding limit.",
    )

    @model_validator(mode="after")
    def validate_strategy_entry_fill(self):
        if self.cashSessionHold is not None and (
                not self.fill_model.sameOpenReentry or self.flatten_at_end or self.max_holding_bars
                or self.strategyNextOpenSchedule is not None or self.strategySessionClose is not None
                or self.dailyExecutionClock is not None or self.sourceExecutionContract is not None):
            raise ValueError("cash session hold requires one next-open lot with no competing schedule")
        if self.fill_model.sameOpenReentry and (self.fill_model.type != "next_bar_open"
                or self.entryCapacitySpec is not None or self.allow_pyramiding):
            raise ValueError("sameOpenReentry requires single-position next_bar_open replay")
        if self.sourceExecutionContract is not None:
            from .source_execution import require_execution
            require_execution(self)
        elif self.sourceExecutionFeeOverride is not None or self.sourceExecutionHistoryBinding is not None or self.sourceScoringContract is not None or self.sourceSelectionBinding is not None:
            raise ValueError("source_execution_history_without_contract")
        if self.strategySessionEntryLimit is not None:
            if self.fill_model.type != "next_bar_open" or self.entryCapacitySpec is not None:
                raise ValueError("source session limit v1 requires single-position next_bar_open")
        if self.strategyEntryGeometry is not None and self.fill_model.type != "next_bar_open":
            raise ValueError("strategy entry geometry requires next_bar_open")
        if self.dailyExecutionClock is not None and self.fill_model.type != "next_bar_open":
            raise ValueError("daily execution clock requires next_bar_open")
        if self.entryCapacitySpec is not None:
            if self.default_quantity != 1:
                raise ValueError("entry capacity requires defaultQuantity=1")
            if self.allow_pyramiding:
                raise ValueError("entry capacity cannot use the legacy allowPyramiding flag")
            quantity = getattr(self, "researchQuantity", None)
            if quantity is not None and quantity != {"mode": "FIXED", "fixed": 1}:
                raise ValueError("entry capacity cannot use scaled research sizing")
        if self.strategyEntryPriceBounds is not None and self.fill_model.type != "next_bar_open":
            raise ValueError("strategy entry price bounds require next_bar_open")
        if self.strategyNextOpenSchedule is not None and self.fill_model.type != "next_bar_open":
            raise ValueError("strategy next-open schedule requires next_bar_open")
        return self

    def migrate_holding_limit(self, timeframe: str) -> None:
        """Read legacy minute requests, but persist only the canonical bar count."""
        extras = self.model_extra if self.model_extra is not None else {}
        legacy_minutes = extras.pop("maxHoldingMinutes", extras.pop("max_holding_minutes", None))
        if legacy_minutes is None or "max_holding_bars" in self.model_fields_set:
            return
        minutes = float(legacy_minutes)
        seconds = workflow_timeframe_seconds(timeframe)
        bars = minutes / (seconds / 60) if seconds else 0
        if not math.isfinite(minutes) or not math.isfinite(bars) or minutes < 0 or (
            minutes > 0 and (bars < 1 or not math.isclose(bars, round(bars), rel_tol=0, abs_tol=1e-9))
        ):
            raise ValueError("execution.maxHoldingMinutes must be a positive multiple of the primary timeframe, or 0 for unlimited")
        self.max_holding_bars = round(bars)


HistoricalSlippageModel = StudioBacktestSlippageModel
HistoricalFillModel = StudioBacktestFillModel
HistoricalExecutionConfig = StudioBacktestExecutionConfig



