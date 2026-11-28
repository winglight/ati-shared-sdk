"""Shared sealed ML overlay contracts used by research and historical consumers."""
from __future__ import annotations
import math
from datetime import datetime
from typing import Any, Literal, Mapping, Sequence
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator, model_serializer
from .workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from .historical_runtime.models import StudioBacktestSlippageModel
from .next_open_schedule import StrategyNextOpenPolicy
from .source_session_entry_budget import StrategySessionEntryPolicy
from .strategy_execution import StrategyEntryGeometry
from .historical_runtime.entry_capacity import HistoricalEntryCapacitySpec
from .ml_signal import ConfidencePolicy, MlSignalReceipt, OutputContract, filter_signal, validate_signal_context

def _validate_standard_overlay(overlay, candidate=False):
    if not overlay.schema_version.endswith(".v2"):
        if any(item.signal_receipt is not None or item.score is None for item in overlay.decisions):
            raise ValueError("ml_legacy_overlay_score_required")
        return
    if overlay.output_contract is None or overlay.confidence_policy is None or not overlay.timeframe:
        raise ValueError("ml_overlay_output_contract_required")
    expected_role = "CANDIDATE_FILTER" if candidate else "SIGNAL_SCORE"
    if overlay.output_contract.decision_contract != expected_role:
        raise ValueError("ml_overlay_output_contract_role_mismatch")
    for item in overlay.decisions:
        receipt = item.signal_receipt
        if receipt is None or item.score is not None:
            raise ValueError("ml_standard_overlay_receipt_required_score_forbidden")
        validate_signal_context(receipt, contract_ref=overlay.output_contract.ref,
            bundle_ref=overlay.candidate_models_hash, symbol=item.symbol, timeframe=overlay.timeframe,
            decision_time=item.decision_time, now=receipt.available_at, candidate=receipt.candidate if candidate else None)
        if candidate and (receipt.candidate is None or receipt.candidate.candidate_id != item.candidate_id
                or receipt.candidate.candidate_action != {"LONG": "BUY", "SHORT": "SELL"}[item.side]):
            raise ValueError("ml_overlay_candidate_binding_mismatch")
        effective = filter_signal(receipt, overlay.confidence_policy)["effectiveAction"]
        expected = ("ACCEPT" if effective != "HOLD" else "VETO") if candidate else (effective if effective != "HOLD" else "NO_SCORE")
        if item.action != expected:
            raise ValueError("ml_overlay_effective_action_mismatch")


class StudioSimulationExecutionConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")
    strategyEntryGeometry: StrategyEntryGeometry | None = None
    strategyNextOpenSchedule: StrategyNextOpenPolicy | None = None
    strategySessionEntryLimit: StrategySessionEntryPolicy | None = None
    entryCapacitySpec: HistoricalEntryCapacitySpec | None = None
    sameOpenReentry: StrictBool | None = None
    cashSessionHold: Literal["next_cash_close_next_open.v1"] | None = None
    sharedAccountReplay: StrictBool | None = None

    @model_serializer(mode="wrap")
    def preserve_schedule_absence(self, handler):
        result = handler(self)
        if self.strategyEntryGeometry is None:
            result.pop("strategyEntryGeometry", None)
        if self.strategyNextOpenSchedule is None:
            result.pop("strategyNextOpenSchedule", None)
        if self.strategySessionEntryLimit is None:
            result.pop("strategySessionEntryLimit", None)
        if self.entryCapacitySpec is None:
            result.pop("entryCapacitySpec", None)
        if self.sameOpenReentry is None:
            result.pop("sameOpenReentry", None)
        if self.cashSessionHold is None:
            result.pop("cashSessionHold", None)
        if self.sharedAccountReplay is None:
            result.pop("sharedAccountReplay", None)
        return result

    marketSession: Literal["RTH", "ETH"] | None = Field(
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
    commission_model: str = Field(default="IBKR_DEFAULT", alias="commissionModel")
    fee_profile_id: str | None = Field(default=None, alias="feeProfileId")
    cost_profile_id: str | None = Field(default=None, alias="costProfileId")
    fill_profile_id: str | None = Field(default=None, alias="fillProfileId")
    execution_profile_id: str | None = Field(default=None, alias="executionProfileId")
    fill_model: str = Field(default="next_bar_open", alias="fillModel")
    slippage_model: StudioBacktestSlippageModel = Field(
        default_factory=StudioBacktestSlippageModel, alias="slippageModel",
        description="Baseline historical fill costs; slippageTicks remain Monte Carlo stress scenarios.",
    )
    slippage_ticks: list[float] = Field(default_factory=lambda: [0.0, 1.0, 2.0], alias="slippageTicks")
    commission_multiplier: float = Field(
        default=1.0, ge=1.0, le=10.0, alias="commissionMultiplier"
    )

    @model_validator(mode="after")
    def _validate_slippage_stress_ticks(self) -> "StudioSimulationExecutionConfig":
        if self.sameOpenReentry and (self.fill_model != "next_bar_open" or self.entryCapacitySpec is not None
                                     or getattr(self, "allowPyramiding", False)):
            raise ValueError("sameOpenReentry requires single-position next_bar_open replay")
        if self.strategySessionEntryLimit is not None and (self.fill_model != "next_bar_open" or self.entryCapacitySpec is not None):
            raise ValueError("source session limit requires single-position next_bar_open")
        if self.strategyEntryGeometry is not None and self.fill_model != "next_bar_open":
            raise ValueError("strategy entry geometry requires next_bar_open")
        if self.entryCapacitySpec is not None:
            if self.default_quantity != 1 or getattr(self, "allowPyramiding", False):
                raise ValueError("entry capacity requires single-contract independent entries")
            quantity = getattr(self, "researchQuantity", None)
            if quantity is not None and quantity != {"mode": "FIXED", "fixed": 1}:
                raise ValueError("entry capacity cannot use scaled research sizing")
        if self.strategyNextOpenSchedule is not None and self.fill_model != "next_bar_open":
            raise ValueError("strategy next-open schedule requires next_bar_open")
        if not math.isfinite(self.slippage_model.ticks) or not math.isfinite(self.slippage_model.tick_size):
            raise ValueError("Historical slippage values must be finite")
        if not self.slippage_ticks:
            raise ValueError("slippageTicks must contain at least one stress scenario")
        if any(not math.isfinite(value) or value < 0 for value in self.slippage_ticks):
            raise ValueError("slippageTicks values must be finite and non-negative")
        self.slippage_ticks = list(dict.fromkeys(float(value) for value in self.slippage_ticks))
        return self


class StudioSimulationMlCandidateDecision(BaseModel):
    """One frozen Candidate Filter decision supplied by ML Research."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_ordinal: int = Field(alias="sourceOrdinal", ge=1)
    candidate_id: str = Field(alias="candidateId", min_length=1, max_length=191)
    event_time: datetime = Field(alias="eventTime")
    decision_time: datetime = Field(alias="decisionTime")
    symbol: str = Field(min_length=1, max_length=64)
    side: Literal["LONG", "SHORT"]
    split: Literal["HOLDOUT", "POLICY_TUNE", "DEVELOPMENT_TEST", "ENGINEERING_FIXTURE"] = "HOLDOUT"
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    signal_receipt: MlSignalReceipt | None = Field(default=None, alias="signalReceipt")
    action: Literal["ACCEPT", "VETO"]


class StudioSimulationMlDecisionOverlay(BaseModel):
    """Internal-only, complete and fail-closed model decision overlay."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-candidate-decision-overlay.v1", "ml-candidate-decision-overlay.v2"] = Field(
        alias="schemaVersion"
    )
    source_run_id: str = Field(alias="sourceRunId", min_length=1, max_length=191)
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1, max_length=191)
    stage_attempt_id: str = Field(alias="stageAttemptId", min_length=1, max_length=191)
    candidate_models_hash: str = Field(alias="candidateModelsHash", min_length=64, max_length=64)
    decision_policy_hash: str = Field(alias="decisionPolicyHash", min_length=64, max_length=64)
    dataset_hash: str = Field(alias="datasetHash", min_length=64, max_length=64)
    source_run_hash: str = Field(alias="sourceRunHash", min_length=64, max_length=64)
    coverage_complete: Literal[True] = Field(alias="coverageComplete")
    unregistered_candidate_action: Literal["VETO"] = Field(
        default="VETO", alias="unregisteredCandidateAction"
    )
    decisions: list[StudioSimulationMlCandidateDecision] = Field(min_length=1)
    output_contract: OutputContract | None = Field(default=None, alias="outputContract")
    confidence_policy: ConfidencePolicy | None = Field(default=None, alias="confidencePolicy")
    timeframe: str | None = None

    @model_validator(mode="after")
    def _validate_identity(self) -> "StudioSimulationMlDecisionOverlay":
        _validate_standard_overlay(self, candidate=True)
        identities = [item.source_ordinal for item in self.decisions]
        if len(identities) != len(set(identities)):
            raise ValueError("ML decision overlay sourceOrdinal values must be unique")
        if any(item.decision_time <= item.event_time for item in self.decisions):
            raise ValueError("ML decision overlay decisionTime must follow eventTime")
        return self


class StudioSimulationMlCanonicalAuditRequest(BaseModel):
    """Internal request to replay a sealed ML overlay through Studio semantics."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_run_id: str = Field(alias="sourceRunId", min_length=1, max_length=191)
    overlay: StudioSimulationMlDecisionOverlay
    cost_multiplier: float = Field(alias="costMultiplier", ge=1.0, le=10.0)
    start_time: datetime | None = Field(default=None, alias="startTime")
    end_time: datetime | None = Field(default=None, alias="endTime")

    @model_validator(mode="after")
    def validate_scoped_window(self):
        if (self.start_time is None) != (self.end_time is None) or (self.start_time is not None and self.end_time <= self.start_time):
            raise ValueError("ml_candidate_audit_window_invalid")
        return self


class StudioSimulationMlSignalScoreDecision(BaseModel):
    """One frozen direct-model decision bound to an exact closed bar."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_ordinal: int = Field(alias="sourceOrdinal", ge=1)
    decision_time: datetime = Field(alias="decisionTime")
    symbol: str = Field(min_length=1, max_length=64)
    split: Literal["HOLDOUT", "POLICY_TUNE", "DEVELOPMENT_TEST", "ENGINEERING_FIXTURE"] = "HOLDOUT"
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    signal_receipt: MlSignalReceipt | None = Field(default=None, alias="signalReceipt")
    action: Literal["BUY", "SELL", "NO_SCORE"]


class StudioSimulationMlSignalScoreOverlay(BaseModel):
    """Internal-only complete Holdout decision stream for a direct ML strategy."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-signal-score-overlay.v1", "ml-signal-score-overlay.v2"] = Field(
        alias="schemaVersion"
    )
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1, max_length=191)
    stage_attempt_id: str = Field(alias="stageAttemptId", min_length=1, max_length=191)
    candidate_models_hash: str = Field(alias="candidateModelsHash", min_length=64, max_length=64)
    decision_policy_hash: str = Field(alias="decisionPolicyHash", min_length=64, max_length=64)
    dataset_hash: str = Field(alias="datasetHash", min_length=64, max_length=64)
    coverage_complete: Literal[True] = Field(alias="coverageComplete")
    decisions: list[StudioSimulationMlSignalScoreDecision] = Field(min_length=1)
    output_contract: OutputContract | None = Field(default=None, alias="outputContract")
    confidence_policy: ConfidencePolicy | None = Field(default=None, alias="confidencePolicy")
    timeframe: str | None = None

    @model_validator(mode="after")
    def _validate_identity(self) -> "StudioSimulationMlSignalScoreOverlay":
        _validate_standard_overlay(self)
        ordinals = [item.source_ordinal for item in self.decisions]
        clocks = [item.decision_time for item in self.decisions]
        if len(ordinals) != len(set(ordinals)):
            raise ValueError("Signal Score sourceOrdinal values must be unique")
        if len(clocks) != len(set(clocks)):
            raise ValueError("Signal Score decisionTime values must be unique")
        if any(right <= left for left, right in zip(clocks, clocks[1:], strict=False)):
            raise ValueError("Signal Score decisions must be ordered by decisionTime")
        return self


class StudioSimulationMlSignalScoreAuditRequest(BaseModel):
    """Internal request to replay a direct ML decision stream through Studio."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow: StrategyStudioWorkflowDefinition
    start_time: datetime = Field(alias="startTime")
    end_time: datetime = Field(alias="endTime")
    overlay: StudioSimulationMlSignalScoreOverlay
    cost_multiplier: float = Field(alias="costMultiplier", ge=1.0, le=10.0)
    execution: StudioSimulationExecutionConfig | None = None
    market_data_source_bindings: dict[str, dict[str, str]] = Field(default_factory=dict, alias="marketDataSourceBindings")
    market_data_adjustment_view: Literal["raw", "qfq_split", "hfq_split"] | None = Field(default=None, alias="marketDataAdjustmentView")

    @model_validator(mode="after")
    def _validate_window(self) -> "StudioSimulationMlSignalScoreAuditRequest":
        if self.end_time <= self.start_time:
            raise ValueError("endTime must be greater than startTime")
        return self


class StudioSimulationMlTargetPositionDecision(BaseModel):
    """One frozen target-position proposal bound to an exact closed bar."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_ordinal: int = Field(alias="sourceOrdinal", ge=1)
    decision_time: datetime = Field(alias="decisionTime")
    symbol: str = Field(min_length=1, max_length=64)
    split: Literal["HOLDOUT"] = "HOLDOUT"
    target_position: Literal[-1, 0, 1] = Field(alias="targetPosition")
    confidence: float = Field(ge=0.0, le=1.0)


class StudioSimulationMlTargetPositionOverlay(BaseModel):
    """Internal-only complete Holdout proposal stream for Offline RL."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-target-position-overlay.v1"] = Field(
        alias="schemaVersion"
    )
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1, max_length=191)
    stage_attempt_id: str = Field(alias="stageAttemptId", min_length=1, max_length=191)
    policy_candidates_hash: str = Field(
        alias="policyCandidatesHash", min_length=64, max_length=64
    )
    decision_policy_hash: str = Field(alias="decisionPolicyHash", min_length=64, max_length=64)
    dataset_hash: str = Field(alias="datasetHash", min_length=64, max_length=64)
    action_spec_hash: str = Field(alias="actionSpecHash", min_length=64, max_length=64)
    coverage_complete: Literal[True] = Field(alias="coverageComplete")
    decisions: list[StudioSimulationMlTargetPositionDecision] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_identity(self) -> "StudioSimulationMlTargetPositionOverlay":
        ordinals = [item.source_ordinal for item in self.decisions]
        clocks = [item.decision_time for item in self.decisions]
        if len(ordinals) != len(set(ordinals)):
            raise ValueError("Target Position sourceOrdinal values must be unique")
        if len(clocks) != len(set(clocks)):
            raise ValueError("Target Position decisionTime values must be unique")
        if any(right <= left for left, right in zip(clocks, clocks[1:], strict=False)):
            raise ValueError("Target Position decisions must be ordered by decisionTime")
        return self


class StudioSimulationMlTargetPositionAuditRequest(BaseModel):
    """Internal request to replay target-position proposals through Studio."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow: StrategyStudioWorkflowDefinition
    start_time: datetime = Field(alias="startTime")
    end_time: datetime = Field(alias="endTime")
    overlay: StudioSimulationMlTargetPositionOverlay
    cost_multiplier: float = Field(alias="costMultiplier", ge=1.0, le=10.0)

    @model_validator(mode="after")
    def _validate_window(self) -> "StudioSimulationMlTargetPositionAuditRequest":
        if self.end_time <= self.start_time:
            raise ValueError("endTime must be greater than startTime")
        return self
