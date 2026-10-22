"""Versioned supervised ML output and the single confidence filter.

Raw model values never enter the business filter. Historical v1 score policies
remain in ml_model_runtime; this module deliberately cannot infer their events.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, model_validator, model_serializer

Action = Literal["BUY", "SELL", "HOLD"]
Probability = StrictFloat | StrictInt


def content_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(dict(value), sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True, allow_nan=False).encode()).hexdigest()


class SignalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, frozen=True)


class OutputClass(SignalModel):
    label: str = Field(min_length=1)
    event: str = Field(min_length=1)
    action: Literal["BUY", "SELL", "HOLD", "CANDIDATE"]


class ProbabilityPopulation(SignalModel):
    kind: Literal["CONDITIONAL_NON_NEUTRAL"]
    neutral_band_bps: StrictFloat | StrictInt = Field(alias="neutralBandBps", ge=0)
    return_measure: Literal["SIMPLE_RETURN"] = Field(alias="returnMeasure")

    @model_validator(mode="after")
    def finite_band(self):
        if not math.isfinite(self.neutral_band_bps):
            raise ValueError("ml_population_band_not_finite")
        return self


class OutputContract(SignalModel):
    schema_version: Literal["ati.ml_output_contract.v1", "ati.ml_output_contract.v2"] = Field(default="ati.ml_output_contract.v1", alias="schemaVersion")
    probability_population: ProbabilityPopulation | None = Field(default=None, alias="probabilityPopulation")
    decision_contract: Literal["SIGNAL_SCORE", "CANDIDATE_FILTER"] = Field(alias="decisionContract")
    label_spec_ref: str = Field(alias="labelSpecRef", pattern=r"^[0-9a-f]{64}$")
    horizon_bars: int | None = Field(default=None, alias="horizonBars", ge=1)
    session_horizon: dict[str, Any] | None = Field(default=None, alias="sessionHorizon")
    hold_meaning: Literal["NO_NEW_DIRECTIONAL_ENTRY"] = Field(default="NO_NEW_DIRECTIONAL_ENTRY", alias="holdMeaning")
    raw_output_kind: Literal["BINARY_PROBABILITY", "CLASS_PROBABILITIES", "BINARY_LOGIT"] = Field(alias="rawOutputKind")
    raw_output_unit: Literal["PROBABILITY", "LOG_ODDS"] = Field(alias="rawOutputUnit")
    classes: tuple[OutputClass, ...] = Field(min_length=2)
    mutually_exclusive_exhaustive: Literal[True] = Field(alias="mutuallyExclusiveExhaustive")
    positive_class: str | None = Field(default=None, alias="positiveClass")
    probability_source: Literal["NATIVE", "MODEL_LOGISTIC_LINK"] = Field(alias="probabilitySource")
    calibration: Literal["NONE"] = "NONE"
    calibration_quality: Literal["NOT_EVALUATED", "EVALUATED"] = Field(default="NOT_EVALUATED", alias="calibrationQuality")
    selector: Literal["ARGMAX_ABSTAIN_ON_TIE"] = "ARGMAX_ABSTAIN_ON_TIE"

    @model_serializer(mode="wrap")
    def preserve_legacy_hash(self, handler):
        result = handler(self)
        if self.session_horizon is None:
            result.pop("sessionHorizon", None)
            result.pop("session_horizon", None)
        if self.probability_population is None:
            result.pop("probabilityPopulation", None)
            result.pop("probability_population", None)
        return result

    @model_validator(mode="after")
    def validate_semantics(self) -> "OutputContract":
        if (self.schema_version == "ati.ml_output_contract.v2") != (self.probability_population is not None):
            raise ValueError("ml_output_population_version_mismatch")
        if self.probability_population is not None and (self.decision_contract != "SIGNAL_SCORE" or self.session_horizon is None):
            raise ValueError("ml_conditional_population_event_contract_required")
        if self.session_horizon is None:
            if self.horizon_bars is None:
                raise ValueError("ml_output_horizon_required")
        else:
            from .ivu_direction_adapter import HORIZON
            from .microstructure_features import HORIZON as MICRO_HORIZON
            if self.horizon_bars is not None or self.session_horizon not in (HORIZON, MICRO_HORIZON) or self.decision_contract != "SIGNAL_SCORE":
                raise ValueError("ml_output_session_horizon_invalid")
        labels = [item.label for item in self.classes]
        if len(set(labels)) != len(labels) or len({item.action for item in self.classes}) != len(labels):
            raise ValueError("ml_output_classes_ambiguous")
        if self.raw_output_kind != "CLASS_PROBABILITIES":
            if len(labels) != 2 or self.positive_class not in labels:
                raise ValueError("ml_output_binary_classes_required")
        elif self.positive_class is not None:
            raise ValueError("ml_output_vector_positive_class_forbidden")
        logit = self.raw_output_kind == "BINARY_LOGIT"
        if (self.raw_output_unit != ("LOG_ODDS" if logit else "PROBABILITY")
                or self.probability_source != ("MODEL_LOGISTIC_LINK" if logit else "NATIVE")):
            raise ValueError("ml_output_probability_source_mismatch")
        actions = {item.action for item in self.classes}
        if self.decision_contract == "CANDIDATE_FILTER":
            if actions != {"CANDIDATE", "HOLD"}:
                raise ValueError("ml_candidate_output_classes_invalid")
        elif "CANDIDATE" in actions:
            raise ValueError("ml_signal_candidate_action_forbidden")
        return self

    @property
    def ref(self) -> str:
        return content_hash(self.model_dump(by_alias=True, mode="json"))


class StandardSignal(SignalModel):
    action: Action
    confidence: Probability

    @model_validator(mode="after")
    def validate_probability(self) -> "StandardSignal":
        _probability(self.confidence)
        return self


class CandidateBinding(SignalModel):
    candidate_id: str = Field(alias="candidateId", min_length=1)
    candidate_action: Literal["BUY", "SELL"] = Field(alias="candidateAction")
    candidate_time: datetime = Field(alias="candidateTime")
    source_strategy_ref: str = Field(alias="sourceStrategyRef", min_length=1)


class MlSignalReceipt(SignalModel):
    schema_version: Literal["ati.ml_signal.v1"] = Field(default="ati.ml_signal.v1", alias="schemaVersion")
    contract_ref: str = Field(alias="contractRef", pattern=r"^[0-9a-f]{64}$")
    bundle_ref: str = Field(alias="bundleRef", pattern=r"^[0-9a-f]{64}$")
    inference_id: str = Field(alias="inferenceId", min_length=1)
    symbol: str = Field(min_length=1)
    timeframe: str = Field(min_length=1)
    decision_time: datetime = Field(alias="decisionTime")
    information_cutoff: datetime = Field(alias="informationCutoff")
    available_at: datetime = Field(alias="availableAt")
    valid_until: datetime = Field(alias="validUntil")
    status: Literal["OK", "ABSTAIN", "NOT_READY", "ERROR"]
    reason_code: str = Field(alias="reasonCode", min_length=1)
    signal: StandardSignal | None
    candidate: CandidateBinding | None = None

    @model_validator(mode="after")
    def validate_state_and_clock(self) -> "MlSignalReceipt":
        if (self.status == "OK") != (self.signal is not None):
            raise ValueError("ml_signal_status_payload_mismatch")
        clocks = (self.information_cutoff, self.decision_time, self.available_at, self.valid_until)
        if any(t.tzinfo is None or t.utcoffset() is None for t in clocks):
            raise ValueError("ml_signal_timezone_required")
        if not self.information_cutoff <= self.decision_time <= self.available_at < self.valid_until:
            raise ValueError("ml_signal_clock_invalid")
        if self.candidate is not None:
            if self.candidate.candidate_time.tzinfo is None or self.candidate.candidate_time != self.decision_time:
                raise ValueError("ml_candidate_clock_mismatch")
            if self.signal is not None and self.signal.action not in {"HOLD", self.candidate.candidate_action}:
                raise ValueError("ml_candidate_direction_mismatch")
        return self


class ConfidencePolicy(SignalModel):
    schema_version: Literal["ati.ml_confidence_policy.v1"] = Field(default="ati.ml_confidence_policy.v1", alias="schemaVersion")
    threshold_path: Literal["signal.confidence"] = Field(default="signal.confidence", alias="thresholdPath")
    confidence_threshold: Probability = Field(alias="confidenceThreshold")
    owner: Literal["SHARED_SDK"] = "SHARED_SDK"

    @model_validator(mode="after")
    def validate_threshold(self) -> "ConfidencePolicy":
        _probability(self.confidence_threshold)
        return self

    @property
    def ref(self) -> str:
        return content_hash(self.model_dump(by_alias=True, mode="json"))


def _probability(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("ml_probability_invalid")
    return float(value)


def select_signal(contract: OutputContract, raw: Any, *, candidate: CandidateBinding | None = None) -> tuple[str, str, StandardSignal | None]:
    """Convert only declared native probabilities/model logits, never scores."""
    if (contract.decision_contract == "CANDIDATE_FILTER") != (candidate is not None):
        raise ValueError("ml_output_candidate_binding_required")
    if contract.raw_output_kind == "CLASS_PROBABILITIES":
        if not isinstance(raw, (list, tuple)) or len(raw) != len(contract.classes):
            raise ValueError("ml_probability_vector_shape_invalid")
        probabilities = [_probability(item) for item in raw]
        if abs(sum(probabilities) - 1.0) > 1e-6:
            raise ValueError("ml_probability_vector_sum_invalid")
    else:
        if contract.raw_output_kind == "BINARY_LOGIT":
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
                raise ValueError("ml_logit_invalid")
            p = 1 / (1 + math.exp(-raw)) if raw >= 0 else math.exp(raw) / (1 + math.exp(raw))
        else:
            p = _probability(raw)
        probabilities = [p if item.label == contract.positive_class else 1 - p for item in contract.classes]
    if contract.probability_population is not None:
        # Conditional probabilities are not unconditional action confidence.
        # No execution consumer/policy for this population is frozen yet.
        return "NOT_READY", "CONDITIONAL_POPULATION_POLICY_NOT_FROZEN", None
    maximum = max(probabilities)
    selected = [i for i, p in enumerate(probabilities) if p == maximum]
    if len(selected) != 1:
        return "ABSTAIN", "CLASS_PROBABILITY_TIE", None
    output_class = contract.classes[selected[0]]
    action = candidate.candidate_action if output_class.action == "CANDIDATE" and candidate else output_class.action
    return "OK", "PREDICTED_CLASS", StandardSignal(action=action, confidence=maximum)


def build_signal_receipt(contract: OutputContract, raw: Any, *, candidate: CandidateBinding | None = None, **identity: Any) -> MlSignalReceipt:
    state, reason, signal = select_signal(contract, raw, candidate=candidate)
    return MlSignalReceipt(contractRef=contract.ref, status=state, reasonCode=reason,
                           signal=signal, candidate=candidate, **identity)


def validate_signal_context(receipt: MlSignalReceipt, *, contract_ref: str, bundle_ref: str,
                            symbol: str, timeframe: str, decision_time: datetime, now: datetime,
                            candidate: CandidateBinding | None = None) -> None:
    if (receipt.contract_ref != contract_ref or receipt.bundle_ref != bundle_ref
            or receipt.symbol != symbol or receipt.timeframe != timeframe
            or receipt.decision_time != decision_time or receipt.candidate != candidate):
        raise ValueError("ml_signal_identity_mismatch")
    if not receipt.available_at <= now < receipt.valid_until:
        raise ValueError("ml_signal_unavailable_or_expired")


def filter_signal(receipt: MlSignalReceipt, policy: ConfidencePolicy) -> dict[str, Any]:
    """Return independent consumption evidence; never overwrite model signal."""
    if receipt.status != "OK":
        reason, passed, action = receipt.status, False, "HOLD"
    elif receipt.signal.action == "HOLD":
        reason, passed, action = "MODEL_HOLD", False, "HOLD"
    else:
        passed = receipt.signal.confidence >= policy.confidence_threshold
        reason = "CONFIDENCE_PASSED" if passed else "LOW_CONFIDENCE"
        action = receipt.signal.action if passed else "HOLD"
    return {"sourceInferenceId": receipt.inference_id, "policyRef": policy.ref,
            "thresholdPath": policy.threshold_path, "threshold": policy.confidence_threshold,
            "confidencePassed": passed, "reasonCode": reason, "effectiveAction": action}


def validate_signal_policy_for_diagnostics(policy: Mapping[str, Any]) -> tuple[OutputContract, ConfidencePolicy]:
    if policy.get("schemaVersion") != "ml-decision-policy.v2":
        raise ValueError("ml_standard_signal_policy_required")
    contract = OutputContract.model_validate(policy.get("outputContract"))
    confidence = ConfidencePolicy.model_validate(policy.get("confidencePolicy"))
    if policy.get("outputContractRef") != contract.ref or policy.get("decisionContract") != contract.decision_contract:
        raise ValueError("ml_output_contract_hash_or_role_mismatch")
    if "mapping" in policy or policy.get("missingInputAction") != "BLOCK_NEW_ENTRY":
        raise ValueError("ml_standard_signal_hidden_mapping_forbidden")
    return contract, confidence


def validate_signal_policy(policy: Mapping[str, Any]) -> tuple[OutputContract, ConfidencePolicy]:
    contract, confidence = validate_signal_policy_for_diagnostics(policy)
    if contract.probability_population is not None:
        raise ValueError("ml_conditional_population_policy_not_frozen")
    return contract, confidence


def signal_funnel(receipts: list[MlSignalReceipt], policy: ConfidencePolicy) -> dict[str, int]:
    counts = {key: 0 for key in ("BUY", "SELL", "MODEL_HOLD", "LOW_CONFIDENCE", "CONFIDENCE_PASSED", "ABSTAIN", "NOT_READY", "ERROR")}
    for receipt in receipts:
        result = filter_signal(receipt, policy)
        counts[result["reasonCode"]] += 1
        if receipt.signal is not None and receipt.signal.action in {"BUY", "SELL"}:
            counts[receipt.signal.action] += 1
    return counts
