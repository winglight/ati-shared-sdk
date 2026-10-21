"""Portable, fail-closed contract for ML StrategyPackage runtime payloads."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Literal, Mapping

from pydantic import model_serializer, BaseModel, ConfigDict, Field, StrictInt, model_serializer, model_validator

_CONTENT_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


class MlStrategyPackageError(ValueError):
    """Raised when an ML package cannot be trusted or executed exactly."""


class MlPackagedArtifact(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    artifact_type: str = Field(alias="artifactType", min_length=1)
    schema_version: str = Field(alias="schemaVersion", min_length=1)
    content_hash: str = Field(alias="contentHash", min_length=64, max_length=71)
    payload: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_content_hash(self) -> "MlPackagedArtifact":
        normalized = self.content_hash.strip().lower()
        if not _CONTENT_HASH_RE.fullmatch(normalized):
            raise ValueError("ml_artifact_content_hash_invalid")
        self.content_hash = normalized.removeprefix("sha256:")
        if self.payload is not None:
            actual = hashlib.sha256(_canonical_json(self.payload)).hexdigest()
            if actual != self.content_hash:
                raise ValueError("ml_artifact_inline_payload_hash_mismatch")
        return self


class MlInferenceRuntimeManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-inference-runtime.v1"] = Field(
        default="ml-inference-runtime.v1", alias="schemaVersion"
    )
    runtime_id: Literal["ati-ml-inference-runtime"] = Field(alias="runtimeId")
    contract_version: Literal["ml-decision.v1", "ml-decision.v2"] = Field(alias="contractVersion")
    image_digest: str = Field(alias="imageDigest", min_length=71, max_length=71)
    supported_contracts: list[
        Literal["CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"]
    ] = Field(alias="supportedContracts", min_length=1)
    source_revision: str = Field(alias="sourceRevision", min_length=1)
    shared_kernel_digest: str | None = Field(default=None, alias="sharedKernelDigest", pattern=r"^[0-9a-f]{64}$")

    @model_serializer(mode="wrap")
    def serialize_manifest(self, handler):
        value = handler(self)
        if self.shared_kernel_digest is None:
            value.pop("sharedKernelDigest", None)
            value.pop("shared_kernel_digest", None)
        return value

    @model_validator(mode="after")
    def validate_image_digest(self) -> "MlInferenceRuntimeManifest":
        self.image_digest = self.image_digest.strip().lower()
        if not _IMAGE_DIGEST_RE.fullmatch(self.image_digest):
            raise ValueError("ml_runtime_image_digest_invalid")
        if len(set(self.supported_contracts)) != len(self.supported_contracts):
            raise ValueError("ml_runtime_supported_contracts_duplicate")
        return self


class MlUpstreamStrategySpecRef(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    strategy_id: str = Field(alias="strategyId", min_length=1)
    version: int = Field(gt=0)
    spec_hash: str = Field(alias="specHash", min_length=64, max_length=71)

    @model_validator(mode="after")
    def validate_spec_hash(self) -> "MlUpstreamStrategySpecRef":
        normalized = self.spec_hash.strip().lower()
        if not _CONTENT_HASH_RE.fullmatch(normalized):
            raise ValueError("ml_upstream_strategy_spec_hash_invalid")
        self.spec_hash = normalized.removeprefix("sha256:")
        return self


class MlStrategyReleaseManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-strategy-package-release.v1"] = Field(
        default="ml-strategy-package-release.v1", alias="schemaVersion"
    )
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1)
    research_run_id: str = Field(alias="researchRunId", min_length=1)
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(alias="decisionContract")
    research_track: Literal[
        "SUPERVISED_TABULAR", "SUPERVISED_SEQUENCE", "OFFLINE_RL"
    ] = Field(alias="researchTrack")
    strategy_package_hash: str = Field(
        alias="strategyPackageHash", min_length=64, max_length=71
    )
    released_by: str = Field(alias="releasedBy", min_length=1)
    released_at: str = Field(alias="releasedAt", min_length=1)

    @model_validator(mode="after")
    def validate_package_hash(self) -> "MlStrategyReleaseManifest":
        normalized = self.strategy_package_hash.strip().lower()
        if not _CONTENT_HASH_RE.fullmatch(normalized):
            raise ValueError("ml_strategy_package_release_hash_invalid")
        self.strategy_package_hash = normalized.removeprefix("sha256:")
        return self


class MlStrategyReleaseSignature(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    algorithm: Literal["HMAC-SHA256"] = "HMAC-SHA256"
    key_id: str = Field(alias="keyId", min_length=1)
    value: str = Field(pattern=r"^[0-9a-f]{64}$")


class MlObservationGateThresholds(BaseModel):
    """Frozen M14 gate values supplied by Cloud and enforced by Local Runtime."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    minimum_sessions: int = Field(alias="minimumSessions", ge=1)
    minimum_decisions: int = Field(alias="minimumDecisions", ge=1)
    maximum_missing_rate: float = Field(alias="maximumMissingRate", ge=0, le=1)
    maximum_error_rate: float = Field(alias="maximumErrorRate", ge=0, le=1)
    maximum_p95_latency_ms: float = Field(alias="maximumP95LatencyMs", gt=0)
    require_zero_orders: Literal[True] = Field(default=True, alias="requireZeroOrders")


class MlObservationMetrics(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    sessions: int = Field(ge=0)
    decisions: int = Field(ge=0)
    accepted: int = Field(default=0, ge=0)
    vetoed: int = Field(default=0, ge=0)
    buys: int = Field(default=0, ge=0)
    sells: int = Field(default=0, ge=0)
    signal_funnel: dict[str, StrictInt] | None = Field(default=None, alias="signalFunnel")

    @model_serializer(mode="wrap")
    def serialize_legacy_compatible(self, handler):
        value = handler(self)
        if self.signal_funnel is None:
            value.pop("signalFunnel", None)
            value.pop("signal_funnel", None)
        return value

    no_scores: int = Field(default=0, alias="noScores", ge=0)
    short_positions: int = Field(default=0, alias="shortPositions", ge=0)
    flat_positions: int = Field(default=0, alias="flatPositions", ge=0)
    long_positions: int = Field(default=0, alias="longPositions", ge=0)
    missing_inputs: int = Field(alias="missingInputs", ge=0)
    runtime_errors: int = Field(alias="runtimeErrors", ge=0)
    p95_latency_ms: float | None = Field(default=None, alias="p95LatencyMs", ge=0)
    orders_submitted: int = Field(alias="ordersSubmitted", ge=0)

class MlObservationReport(BaseModel):
    """Signed, immutable M14 evidence sealed by Local Spec Runtime.

    The report contains aggregate evidence only. It is hash-bound to the exact
    package artifacts and runtime protocol, so Cloud never trusts browser-made
    metrics or a report produced for another deployment/package.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-observation-report.v1"] = Field(
        default="ml-observation-report.v1", alias="schemaVersion"
    )
    report_id: str = Field(alias="reportId", min_length=1)
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1)
    research_run_id: str = Field(alias="researchRunId", min_length=1)
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(default="CANDIDATE_FILTER", alias="decisionContract")
    deployment_id: int = Field(alias="deploymentId", ge=1)
    package_hash: str = Field(alias="packageHash", min_length=64, max_length=71)
    feature_graph_hash: str = Field(alias="featureGraphHash", min_length=64, max_length=71)
    model_hash: str = Field(alias="modelHash", min_length=64, max_length=71)
    decision_policy_hash: str = Field(
        alias="decisionPolicyHash", min_length=64, max_length=71
    )
    protocol_hash: str = Field(alias="protocolHash", min_length=64, max_length=71)
    mode: Literal["SHADOW"] = "SHADOW"
    window_start: str = Field(alias="windowStart", min_length=1)
    window_end: str = Field(alias="windowEnd", min_length=1)
    first_event_id: int = Field(alias="firstEventId", ge=1)
    last_event_id: int = Field(alias="lastEventId", ge=1)
    evidence_hash: str = Field(alias="evidenceHash", min_length=64, max_length=71)
    thresholds: MlObservationGateThresholds
    metrics: MlObservationMetrics
    runtime_attestation: dict[str, Any] = Field(alias="runtimeAttestation")
    gate_passed: bool = Field(alias="gatePassed")
    sealed_at: str = Field(alias="sealedAt", min_length=1)
    sealed_by: str = Field(alias="sealedBy", min_length=1)

    @model_validator(mode="after")
    def validate_hashes_and_gate(self) -> "MlObservationReport":
        for field_name in (
            "package_hash",
            "feature_graph_hash",
            "model_hash",
            "decision_policy_hash",
            "protocol_hash",
            "evidence_hash",
        ):
            normalized = str(getattr(self, field_name)).strip().lower()
            if not _CONTENT_HASH_RE.fullmatch(normalized):
                raise ValueError(f"ml_observation_{field_name}_invalid")
            setattr(self, field_name, normalized.removeprefix("sha256:"))
        if self.first_event_id > self.last_event_id:
            raise ValueError("ml_observation_event_range_invalid")
        if self.runtime_attestation.get("contractVersion") == "ml-decision.v2":
            funnel = self.metrics.signal_funnel
            expected = {"BUY", "SELL", "MODEL_HOLD", "LOW_CONFIDENCE", "CONFIDENCE_PASSED", "ABSTAIN", "NOT_READY", "ERROR"}
            if self.decision_contract == "TARGET_POSITION" or not isinstance(funnel, dict) or set(funnel) != expected or any(isinstance(value, bool) or value < 0 for value in funnel.values()):
                raise ValueError("ml_observation_signal_funnel_invalid")
            partition = sum(funnel[key] for key in expected - {"BUY", "SELL"})
            if funnel["BUY"] + funnel["SELL"] != funnel["LOW_CONFIDENCE"] + funnel["CONFIDENCE_PASSED"]:
                raise ValueError("ml_observation_signal_funnel_partition_invalid")
            forbidden = self.metrics.accepted + self.metrics.vetoed + self.metrics.no_scores + self.metrics.short_positions + self.metrics.flat_positions + self.metrics.long_positions
        else:
            if self.metrics.signal_funnel is not None:
                raise ValueError("ml_observation_legacy_signal_funnel_forbidden")
            if self.decision_contract == "CANDIDATE_FILTER":
                partition = self.metrics.accepted + self.metrics.vetoed
                forbidden = (
                    self.metrics.buys
                    + self.metrics.sells
                    + self.metrics.no_scores
                    + self.metrics.short_positions
                    + self.metrics.flat_positions
                    + self.metrics.long_positions
                )
            elif self.decision_contract == "SIGNAL_SCORE":
                partition = self.metrics.buys + self.metrics.sells + self.metrics.no_scores
                forbidden = (
                    self.metrics.accepted
                    + self.metrics.vetoed
                    + self.metrics.short_positions
                    + self.metrics.flat_positions
                    + self.metrics.long_positions
                )
            else:
                partition = (
                    self.metrics.short_positions
                    + self.metrics.flat_positions
                    + self.metrics.long_positions
                )
                forbidden = (
                    self.metrics.accepted
                    + self.metrics.vetoed
                    + self.metrics.buys
                    + self.metrics.sells
                    + self.metrics.no_scores
                )
        if partition != self.metrics.decisions or forbidden != 0:
            raise ValueError("ml_observation_decision_partition_invalid")
        observed = self.metrics.decisions + self.metrics.missing_inputs + self.metrics.runtime_errors
        if self.metrics.signal_funnel is not None:
            observed -= self.metrics.signal_funnel["NOT_READY"] + self.metrics.signal_funnel["ERROR"]
        missing_rate = self.metrics.missing_inputs / observed if observed else 1.0
        error_rate = self.metrics.runtime_errors / observed if observed else 1.0
        expected_gate = (
            self.metrics.sessions >= self.thresholds.minimum_sessions
            and self.metrics.decisions >= self.thresholds.minimum_decisions
            and missing_rate <= self.thresholds.maximum_missing_rate
            and error_rate <= self.thresholds.maximum_error_rate
            and self.metrics.p95_latency_ms is not None
            and self.metrics.p95_latency_ms <= self.thresholds.maximum_p95_latency_ms
            and self.metrics.orders_submitted == 0
        )
        if self.gate_passed != expected_gate:
            raise ValueError("ml_observation_gate_result_invalid")
        return self


class MlObservationReportEnvelope(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    report: MlObservationReport
    signature: MlStrategyReleaseSignature


def compute_ml_observation_protocol_hash(
    *,
    package_hash: str,
    feature_graph_hash: str,
    model_hash: str,
    decision_policy_hash: str,
    thresholds: MlObservationGateThresholds,
    runtime_attestation: Mapping[str, Any],
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = "CANDIDATE_FILTER",
) -> str:
    payload = {
        "schemaVersion": "ml-observation-protocol.v1",
        "mode": "SHADOW",
        "decisionContract": decision_contract,
        "packageHash": str(package_hash).removeprefix("sha256:"),
        "featureGraphHash": str(feature_graph_hash).removeprefix("sha256:"),
        "modelHash": str(model_hash).removeprefix("sha256:"),
        "decisionPolicyHash": str(decision_policy_hash).removeprefix("sha256:"),
        "thresholds": thresholds.model_dump(by_alias=True, mode="json"),
        "runtimeAttestation": dict(runtime_attestation),
    }
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def sign_ml_observation_report(
    report: MlObservationReport,
    *,
    key_id: str,
    secret: str,
) -> MlObservationReportEnvelope:
    if not str(secret):
        raise MlStrategyPackageError("ml_observation_signing_secret_required")
    signature = MlStrategyReleaseSignature(
        keyId=key_id,
        value=hmac.new(
            secret.encode("utf-8"),
            _canonical_json(report.model_dump(by_alias=True, mode="json")),
            hashlib.sha256,
        ).hexdigest(),
    )
    return MlObservationReportEnvelope(report=report, signature=signature)


def verify_ml_observation_report(
    value: Mapping[str, Any],
    *,
    key_id: str,
    secret: str,
) -> MlObservationReport:
    if not str(secret):
        raise MlStrategyPackageError("ml_observation_trust_secret_required")
    try:
        envelope = MlObservationReportEnvelope.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise MlStrategyPackageError(str(exc)) from exc
    if envelope.signature.key_id != key_id:
        raise MlStrategyPackageError("ml_observation_signature_key_mismatch")
    expected = sign_ml_observation_report(
        envelope.report,
        key_id=key_id,
        secret=secret,
    )
    if not hmac.compare_digest(expected.signature.value, envelope.signature.value):
        raise MlStrategyPackageError("ml_observation_signature_invalid")
    expected_protocol = compute_ml_observation_protocol_hash(
        package_hash=envelope.report.package_hash,
        feature_graph_hash=envelope.report.feature_graph_hash,
        model_hash=envelope.report.model_hash,
        decision_policy_hash=envelope.report.decision_policy_hash,
        thresholds=envelope.report.thresholds,
        runtime_attestation=envelope.report.runtime_attestation,
        decision_contract=envelope.report.decision_contract,
    )
    if expected_protocol != envelope.report.protocol_hash:
        raise MlStrategyPackageError("ml_observation_protocol_hash_mismatch")
    return envelope.report


class MlPaperGateThresholds(BaseModel):
    """Frozen RL13 limits for a bounded PAPER deployment."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    minimum_sessions: int = Field(alias="minimumSessions", ge=1)
    minimum_decisions: int = Field(alias="minimumDecisions", ge=1)
    minimum_orders_submitted: int = Field(alias="minimumOrdersSubmitted", ge=1)
    maximum_abs_position: int = Field(alias="maximumAbsPosition", ge=1)
    maximum_order_reject_rate: float = Field(
        alias="maximumOrderRejectRate", ge=0, le=1
    )
    maximum_runtime_errors: int = Field(alias="maximumRuntimeErrors", ge=0)


class MlPaperMetrics(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    sessions: int = Field(ge=0)
    decisions: int = Field(ge=0)
    orders_submitted: int = Field(alias="ordersSubmitted", ge=0)
    orders_accepted: int = Field(alias="ordersAccepted", ge=0)
    orders_rejected: int = Field(alias="ordersRejected", ge=0)
    maximum_abs_position: int = Field(alias="maximumAbsPosition", ge=0)
    runtime_errors: int = Field(alias="runtimeErrors", ge=0)

    @model_validator(mode="after")
    def validate_order_partition(self) -> "MlPaperMetrics":
        if self.orders_accepted + self.orders_rejected != self.orders_submitted:
            raise ValueError("ml_paper_order_partition_invalid")
        return self


class MlPaperReport(BaseModel):
    """Signed RL13 evidence produced only by a stopped PAPER deployment."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-offline-rl-paper-report.v1"] = Field(
        default="ml-offline-rl-paper-report.v1", alias="schemaVersion"
    )
    report_id: str = Field(alias="reportId", min_length=1)
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1)
    research_run_id: str = Field(alias="researchRunId", min_length=1)
    decision_contract: Literal["TARGET_POSITION"] = Field(
        default="TARGET_POSITION", alias="decisionContract"
    )
    deployment_id: int = Field(alias="deploymentId", ge=1)
    candidate_package_hash: str = Field(
        alias="candidatePackageHash", min_length=64, max_length=71
    )
    shadow_report_hash: str = Field(
        alias="shadowReportHash", min_length=64, max_length=71
    )
    protocol_hash: str = Field(alias="protocolHash", min_length=64, max_length=71)
    mode: Literal["PAPER"] = "PAPER"
    window_start: str = Field(alias="windowStart", min_length=1)
    window_end: str = Field(alias="windowEnd", min_length=1)
    first_event_id: int = Field(alias="firstEventId", ge=1)
    last_event_id: int = Field(alias="lastEventId", ge=1)
    evidence_hash: str = Field(alias="evidenceHash", min_length=64, max_length=71)
    authority_path: list[Literal["RISK", "EXIT_ENGINE", "ORDER"]] = Field(
        alias="authorityPath"
    )
    thresholds: MlPaperGateThresholds
    metrics: MlPaperMetrics
    runtime_attestation: dict[str, Any] = Field(alias="runtimeAttestation")
    rollback_verified: bool = Field(alias="rollbackVerified")
    gate_passed: bool = Field(alias="gatePassed")
    sealed_at: str = Field(alias="sealedAt", min_length=1)
    sealed_by: str = Field(alias="sealedBy", min_length=1)

    @model_validator(mode="after")
    def validate_identity_and_gate(self) -> "MlPaperReport":
        for field_name in (
            "candidate_package_hash",
            "shadow_report_hash",
            "protocol_hash",
            "evidence_hash",
        ):
            normalized = str(getattr(self, field_name)).strip().lower()
            if not _CONTENT_HASH_RE.fullmatch(normalized):
                raise ValueError(f"ml_paper_{field_name}_invalid")
            setattr(self, field_name, normalized.removeprefix("sha256:"))
        if self.first_event_id > self.last_event_id:
            raise ValueError("ml_paper_event_range_invalid")
        if self.authority_path != ["RISK", "EXIT_ENGINE", "ORDER"]:
            raise ValueError("ml_paper_authority_path_invalid")
        reject_rate = (
            self.metrics.orders_rejected / self.metrics.orders_submitted
            if self.metrics.orders_submitted
            else 0.0
        )
        expected_gate = (
            self.metrics.sessions >= self.thresholds.minimum_sessions
            and self.metrics.decisions >= self.thresholds.minimum_decisions
            and self.metrics.orders_submitted
            >= self.thresholds.minimum_orders_submitted
            and self.metrics.maximum_abs_position
            <= self.thresholds.maximum_abs_position
            and reject_rate <= self.thresholds.maximum_order_reject_rate
            and self.metrics.runtime_errors <= self.thresholds.maximum_runtime_errors
            and self.rollback_verified
        )
        if self.gate_passed != expected_gate:
            raise ValueError("ml_paper_gate_result_invalid")
        return self


class MlPaperReportEnvelope(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    report: MlPaperReport
    signature: MlStrategyReleaseSignature


def compute_ml_paper_protocol_hash(
    *,
    candidate_package_hash: str,
    shadow_report_hash: str,
    thresholds: MlPaperGateThresholds,
    runtime_attestation: Mapping[str, Any],
) -> str:
    return hashlib.sha256(
        _canonical_json(
            {
                "schemaVersion": "ml-paper-protocol.v1",
                "mode": "PAPER",
                "decisionContract": "TARGET_POSITION",
                "candidatePackageHash": str(candidate_package_hash).removeprefix(
                    "sha256:"
                ),
                "shadowReportHash": str(shadow_report_hash).removeprefix("sha256:"),
                "authorityPath": ["RISK", "EXIT_ENGINE", "ORDER"],
                "thresholds": thresholds.model_dump(by_alias=True, mode="json"),
                "runtimeAttestation": dict(runtime_attestation),
            }
        )
    ).hexdigest()


def sign_ml_paper_report(
    report: MlPaperReport,
    *,
    key_id: str,
    secret: str,
) -> MlPaperReportEnvelope:
    if not str(secret):
        raise MlStrategyPackageError("ml_paper_signing_secret_required")
    signature = MlStrategyReleaseSignature(
        keyId=key_id,
        value=hmac.new(
            secret.encode("utf-8"),
            _canonical_json(report.model_dump(by_alias=True, mode="json")),
            hashlib.sha256,
        ).hexdigest(),
    )
    return MlPaperReportEnvelope(report=report, signature=signature)


def verify_ml_paper_report(
    value: Mapping[str, Any],
    *,
    key_id: str,
    secret: str,
) -> MlPaperReport:
    if not str(secret):
        raise MlStrategyPackageError("ml_paper_trust_secret_required")
    try:
        envelope = MlPaperReportEnvelope.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise MlStrategyPackageError(str(exc)) from exc
    if envelope.signature.key_id != key_id:
        raise MlStrategyPackageError("ml_paper_signature_key_mismatch")
    expected = sign_ml_paper_report(envelope.report, key_id=key_id, secret=secret)
    if not hmac.compare_digest(expected.signature.value, envelope.signature.value):
        raise MlStrategyPackageError("ml_paper_signature_invalid")
    expected_protocol = compute_ml_paper_protocol_hash(
        candidate_package_hash=envelope.report.candidate_package_hash,
        shadow_report_hash=envelope.report.shadow_report_hash,
        thresholds=envelope.report.thresholds,
        runtime_attestation=envelope.report.runtime_attestation,
    )
    if expected_protocol != envelope.report.protocol_hash:
        raise MlStrategyPackageError("ml_paper_protocol_hash_mismatch")
    return envelope.report


class MlStrategyRuntimeSpec(BaseModel):
    """Typed content stored under StrategyPackage manifest.runtimeSpecs.mlStrategy."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-strategy-runtime.v1"] = Field(
        default="ml-strategy-runtime.v1", alias="schemaVersion"
    )
    package_stage: Literal["SHADOW_CANDIDATE", "PAPER_CANDIDATE", "RELEASED"] = Field(
        default="RELEASED", alias="packageStage"
    )
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1)
    research_run_id: str = Field(alias="researchRunId", min_length=1)
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(alias="decisionContract")
    research_track: Literal[
        "SUPERVISED_TABULAR", "SUPERVISED_SEQUENCE", "OFFLINE_RL"
    ] = Field(alias="researchTrack")
    upstream_strategy_spec_ref: MlUpstreamStrategySpecRef | None = Field(
        default=None, alias="upstreamStrategySpecRef"
    )
    feature_graph: MlPackagedArtifact = Field(alias="featureGraph")
    decision_policy: MlPackagedArtifact = Field(alias="decisionPolicy")
    model_bundle: MlPackagedArtifact = Field(alias="modelBundle")
    parity_report: MlPackagedArtifact = Field(alias="parityReport")
    observation_report: MlPackagedArtifact | None = Field(
        default=None, alias="observationReport"
    )
    runtime_manifest: MlInferenceRuntimeManifest = Field(alias="runtimeManifest")
    observation_thresholds: MlObservationGateThresholds = Field(
        alias="observationThresholds"
    )
    paper_thresholds: MlPaperGateThresholds | None = Field(
        default=None, alias="paperThresholds"
    )
    shadow_report_hash: str | None = Field(default=None, alias="shadowReportHash")
    release_manifest: MlStrategyReleaseManifest | None = Field(
        default=None, alias="releaseManifest"
    )
    signature: MlStrategyReleaseSignature | None = None

    @model_validator(mode="after")
    def validate_contract_and_artifact_roles(self) -> "MlStrategyRuntimeSpec":
        parity_type = {
            "SUPERVISED_TABULAR": "FeatureParityReport.v1",
            "SUPERVISED_SEQUENCE": "InferenceParityReport.v1",
            "OFFLINE_RL": "PolicyParityReport.v1",
        }[self.research_track]
        expected_types: dict[str, tuple[MlPackagedArtifact | None, str]] = {
            "featureGraph": (self.feature_graph, "FeatureSetManifest.v1"),
            "decisionPolicy": (self.decision_policy, "DecisionPolicy.v1"),
            "modelBundle": (self.model_bundle, "ModelBundle.v1"),
            "parityReport": (self.parity_report, parity_type),
            "observationReport": (self.observation_report, "ObservationReport.v1"),
        }
        for field_name, (artifact, expected_type) in expected_types.items():
            if artifact is None:
                if field_name == "observationReport" and self.package_stage == "SHADOW_CANDIDATE":
                    continue
                raise ValueError(f"ml_strategy_package_{field_name}_missing")
            if artifact.artifact_type != expected_type:
                raise ValueError(f"ml_strategy_package_{field_name}_type_invalid")
        if self.package_stage == "SHADOW_CANDIDATE" and self.observation_report is not None:
            raise ValueError("ml_shadow_candidate_observation_report_forbidden")
        if self.package_stage == "PAPER_CANDIDATE":
            if self.research_track != "OFFLINE_RL" or self.decision_contract != "TARGET_POSITION":
                raise ValueError("ml_paper_candidate_offline_rl_target_position_required")
            if self.paper_thresholds is None or self.shadow_report_hash is None:
                raise ValueError("ml_paper_candidate_authorization_missing")
        elif self.paper_thresholds is not None or self.shadow_report_hash is not None:
            if self.package_stage != "RELEASED" or self.research_track != "OFFLINE_RL":
                raise ValueError("ml_paper_authorization_forbidden")
        if self.shadow_report_hash is not None:
            normalized_shadow_hash = self.shadow_report_hash.strip().lower()
            if not _CONTENT_HASH_RE.fullmatch(normalized_shadow_hash):
                raise ValueError("ml_shadow_report_hash_invalid")
            self.shadow_report_hash = normalized_shadow_hash.removeprefix("sha256:")
        if self.decision_contract == "CANDIDATE_FILTER":
            if self.upstream_strategy_spec_ref is None:
                raise ValueError("ml_candidate_filter_upstream_strategy_required")
        elif self.upstream_strategy_spec_ref is not None:
            raise ValueError("ml_non_filter_upstream_strategy_forbidden")
        if self.decision_contract not in self.runtime_manifest.supported_contracts:
            raise ValueError("ml_runtime_does_not_support_decision_contract")
        policy = self.decision_policy.payload
        if policy is None or policy.get("decisionContract") != self.decision_contract:
            raise ValueError("ml_decision_policy_contract_mismatch")
        if self.runtime_manifest.contract_version == "ml-decision.v2":
            from .ml_signal import validate_signal_policy
            if self.decision_contract == "TARGET_POSITION":
                raise ValueError("ml_target_position_requires_independent_v1_protocol")
            contract, _ = validate_signal_policy(policy)
            model = (self.model_bundle.payload or {}).get("model") or {}
            if self.research_track == "SUPERVISED_TABULAR":
                if contract.raw_output_kind != "BINARY_PROBABILITY":
                    raise ValueError("ml_tabular_output_adapter_not_registered")
            elif self.research_track == "SUPERVISED_SEQUENCE":
                declared = model.get("outputContract") or {}
                if (contract.raw_output_kind != "BINARY_LOGIT"
                        or declared.get("rawOutputKind") != contract.raw_output_kind
                        or declared.get("rawOutputUnit") != contract.raw_output_unit
                        or declared.get("eventContractRef") != contract.ref):
                    raise ValueError("ml_sequence_output_contract_mismatch")
        elif policy.get("schemaVersion") == "ml-decision-policy.v2":
            raise ValueError("ml_output_protocol_version_mismatch")
        for artifact in (self.feature_graph, self.decision_policy, self.model_bundle):
            if artifact.payload is None:
                raise ValueError("ml_executable_artifact_inline_payload_required")
        if self.release_manifest is not None:
            if (
                self.release_manifest.model_strategy_id != self.model_strategy_id
                or self.release_manifest.research_run_id != self.research_run_id
                or self.release_manifest.decision_contract != self.decision_contract
                or self.release_manifest.research_track != self.research_track
            ):
                raise ValueError("ml_release_manifest_identity_mismatch")
        return self


def compute_ml_strategy_package_hash(spec: MlStrategyRuntimeSpec) -> str:
    payload = spec.model_dump(
        by_alias=True,
        mode="json",
        exclude={"release_manifest", "signature"},
    )
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def build_ml_release_signature_payload(manifest: MlStrategyReleaseManifest) -> bytes:
    return _canonical_json(manifest.model_dump(by_alias=True, mode="json"))


def sign_ml_release_manifest(
    manifest: MlStrategyReleaseManifest,
    *,
    key_id: str,
    secret: str,
) -> MlStrategyReleaseSignature:
    if not str(secret):
        raise MlStrategyPackageError("ml_package_signing_secret_required")
    digest = hmac.new(
        secret.encode("utf-8"),
        build_ml_release_signature_payload(manifest),
        hashlib.sha256,
    ).hexdigest()
    return MlStrategyReleaseSignature(keyId=key_id, value=digest)


def verify_ml_strategy_runtime_spec(
    value: Mapping[str, Any],
    *,
    key_id: str,
    secret: str,
    require_signature: bool = True,
) -> MlStrategyRuntimeSpec:
    try:
        spec = MlStrategyRuntimeSpec.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise MlStrategyPackageError(str(exc)) from exc
    actual_hash = compute_ml_strategy_package_hash(spec)
    manifest = spec.release_manifest
    signature = spec.signature
    if manifest is None or manifest.strategy_package_hash != actual_hash:
        raise MlStrategyPackageError("ml_strategy_package_hash_mismatch")
    if signature is None:
        if require_signature:
            raise MlStrategyPackageError("ml_strategy_package_signature_missing")
        return spec
    if signature.key_id != key_id:
        raise MlStrategyPackageError("ml_strategy_package_signature_key_mismatch")
    expected = sign_ml_release_manifest(manifest, key_id=key_id, secret=secret)
    if not hmac.compare_digest(expected.value, signature.value):
        raise MlStrategyPackageError("ml_strategy_package_signature_invalid")
    return spec


__all__ = [
    "MlInferenceRuntimeManifest",
    "MlObservationGateThresholds",
    "MlObservationMetrics",
    "MlObservationReport",
    "MlObservationReportEnvelope",
    "MlPaperGateThresholds",
    "MlPaperMetrics",
    "MlPaperReport",
    "MlPaperReportEnvelope",
    "MlPackagedArtifact",
    "MlStrategyPackageError",
    "MlStrategyReleaseManifest",
    "MlStrategyReleaseSignature",
    "MlStrategyRuntimeSpec",
    "MlUpstreamStrategySpecRef",
    "build_ml_release_signature_payload",
    "compute_ml_observation_protocol_hash",
    "compute_ml_paper_protocol_hash",
    "compute_ml_strategy_package_hash",
    "sign_ml_release_manifest",
    "sign_ml_observation_report",
    "sign_ml_paper_report",
    "verify_ml_observation_report",
    "verify_ml_paper_report",
    "verify_ml_strategy_runtime_spec",
]
