"""Bundle and release schemas for Strategy SPEC package transport."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .strategy_spec import StrategySpecDocument


class StrategySpecCompatibilityReport(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    runtime_family: str = Field(alias="runtimeFamily")
    runtime_version: str = Field(alias="runtimeVersion")
    compatible: bool
    issues: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class StrategySpecRuntimeProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    profile_key: str = Field(alias="profileKey")
    runtime_family: str = Field(alias="runtimeFamily")
    runtime_version: str = Field(alias="runtimeVersion")
    supported_node_types: list[str] = Field(default_factory=list, alias="supportedNodeTypes")
    supported_order_modes: list[str] = Field(default_factory=list, alias="supportedOrderModes")
    supported_risk_spec_types: list[str] = Field(
        default_factory=list,
        alias="supportedRiskSpecTypes",
    )
    supported_market_streams: list[str] = Field(
        default_factory=list,
        alias="supportedMarketStreams",
    )


class StrategySpecRuntimeBaselineArtifact(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    source_type: str = Field(alias="sourceType")
    source_id: str | None = Field(default=None, alias="sourceId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow_version: str | int | None = Field(default=None, alias="workflowVersion")
    spec_hash: str | None = Field(default=None, alias="specHash")
    generated_at: str | None = Field(default=None, alias="generatedAt")
    baseline: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)


class StrategySpecReleaseSignature(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    algorithm: str
    key_id: str = Field(alias="keyId")
    value: str


class StrategySpecReleaseMetadata(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    bundle_version: str = Field(default="1.0", alias="bundleVersion")
    schema_version: Literal["spec.v2"] = Field(default="spec.v2", alias="schemaVersion")
    package_key: str = Field(alias="packageKey")
    version_label: str = Field(alias="versionLabel")
    spec_hash: str = Field(alias="specHash")
    compiler_version: str = Field(alias="compilerVersion")
    exported_at: str = Field(alias="exportedAt")
    exported_by: str = Field(alias="exportedBy")
    signature: StrategySpecReleaseSignature | None = None
    release_notes: str | None = Field(default=None, alias="releaseNotes")


class StrategyPackageManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    schema_version: Literal["spec.v2"] = Field(default="spec.v2", alias="schemaVersion")
    package_type: str = Field(default="STRATEGY_DEFINITION_PACKAGE", alias="packageType")
    metadata: dict[str, Any] = Field(default_factory=dict)
    workflow_config: dict[str, Any] = Field(default_factory=dict, alias="workflowConfig")
    universe_spec: dict[str, Any] = Field(default_factory=dict, alias="universeSpec")
    data_subscription_spec: dict[str, Any] = Field(
        default_factory=dict,
        alias="dataSubscriptionSpec",
    )
    signal_graph: dict[str, Any] = Field(default_factory=dict, alias="signalGraph")
    runtime_specs: dict[str, Any] = Field(default_factory=dict, alias="runtimeSpecs")
    simulation_spec: dict[str, Any] = Field(default_factory=dict, alias="simulationSpec")
    metrics_spec: dict[str, Any] = Field(default_factory=dict, alias="metricsSpec")
    trade_plan: dict[str, Any] = Field(default_factory=dict, alias="tradePlan")
    runtime_bindings: dict[str, Any] = Field(default_factory=dict, alias="runtimeBindings")
    ui_layout: dict[str, Any] = Field(default_factory=dict, alias="uiLayout")


class StrategyPackageBundle(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    manifest: StrategyPackageManifest
    normalized_spec: StrategySpecDocument = Field(alias="normalizedSpec")
    compiled_spec: dict[str, Any] = Field(default_factory=dict, alias="compiledSpec")
    ui_layout: dict[str, Any] = Field(default_factory=dict, alias="uiLayout")
    compile_diagnostics: dict[str, Any] = Field(
        default_factory=dict,
        alias="compileDiagnostics",
    )
    simulation_summary: dict[str, Any] = Field(
        default_factory=dict,
        alias="simulationSummary",
    )
    runtime_baseline: StrategySpecRuntimeBaselineArtifact | None = Field(
        default=None,
        alias="runtimeBaseline",
    )
    release_metadata: StrategySpecReleaseMetadata = Field(alias="releaseMetadata")
    compatibility_reports: list[StrategySpecCompatibilityReport] = Field(
        default_factory=list,
        alias="compatibilityReports",
    )

    @model_validator(mode="after")
    def hydrate_runtime_baseline(self) -> "StrategyPackageBundle":
        if self.runtime_baseline is not None:
            return self
        candidate = self.manifest.metrics_spec.get("runtimeBaseline")
        if not isinstance(candidate, dict):
            candidate = self.simulation_summary.get("runtimeBaseline")
        if isinstance(candidate, dict):
            self.runtime_baseline = StrategySpecRuntimeBaselineArtifact.model_validate(candidate)
        return self
