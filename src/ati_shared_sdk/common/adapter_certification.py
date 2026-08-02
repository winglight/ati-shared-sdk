"""U5 adapter capability declarations and mock-only certification."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .schemas.multi_asset_market_data import MARKET_DATA_OBJECT_REGISTRY
from .schemas.unified_runtime import (
    AssetClass,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)

_REQUIRED_MOCK_SCENARIOS = frozenset(
    {
        "partial_fill",
        "reject",
        "cancel_replace",
        "position_reconciliation",
        "balance_reconciliation",
    }
)


class AdapterCapabilityManifestV2(UnifiedRuntimeModel):
    schema_version: Literal["adapter-capability-manifest.v2"] = Field(alias="schemaVersion")
    adapter_id: str = Field(alias="adapterId")
    adapter_version: str = Field(alias="adapterVersion")
    environment: Literal["SIMULATED", "PAPER", "LIVE"]
    mock_only: bool = Field(alias="mockOnly")
    asset_classes: list[AssetClass] = Field(alias="assetClasses", min_length=1)
    data_capabilities: list[str] = Field(alias="dataCapabilities")
    order_types: list[Literal["MARKET", "LIMIT", "STOP", "STOP_LIMIT"]] = Field(alias="orderTypes")
    quantity_precision_by_asset: dict[str, int] = Field(alias="quantityPrecisionByAsset")
    price_precision_by_asset: dict[str, int] = Field(alias="pricePrecisionByAsset")
    supports_partial_fills: bool = Field(alias="supportsPartialFills")
    supports_cancel: bool = Field(alias="supportsCancel")
    supports_replace: bool = Field(alias="supportsReplace")
    supports_reduce_only: bool = Field(alias="supportsReduceOnly")
    supports_oco: bool = Field(alias="supportsOco")
    supports_combo: bool = Field(alias="supportsCombo")
    reconciliation_capabilities: list[Literal["orders", "fills", "positions", "balances"]] = Field(
        alias="reconciliationCapabilities"
    )
    manifest_hash: str | None = Field(default=None, alias="manifestHash")

    @field_validator("adapter_id")
    @classmethod
    def _validate_adapter_id(cls, value: str) -> str:
        return _require_identifier(value, "adapterId")

    @field_validator("adapter_version")
    @classmethod
    def _validate_adapter_version(cls, value: str) -> str:
        return _require_identifier(value, "adapterVersion")

    @field_validator("data_capabilities")
    @classmethod
    def _validate_capabilities(cls, value: list[str]) -> list[str]:
        normalized = [_require_identifier(item, "dataCapabilities") for item in value]
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("dataCapabilities must be unique")
        return normalized

    @field_validator("manifest_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "manifestHash")

    @model_validator(mode="after")
    def _validate_manifest(self) -> "AdapterCapabilityManifestV2":
        if self.mock_only and self.environment != "SIMULATED":
            raise UnifiedRuntimeContractError(
                "mockOnly adapter manifests must use SIMULATED environment"
            )
        if len(set(self.asset_classes)) != len(self.asset_classes):
            raise UnifiedRuntimeContractError("assetClasses must be unique")
        if len(set(self.order_types)) != len(self.order_types):
            raise UnifiedRuntimeContractError("orderTypes must be unique")
        if len(set(self.reconciliation_capabilities)) != len(self.reconciliation_capabilities):
            raise UnifiedRuntimeContractError("reconciliationCapabilities must be unique")
        expected_assets = {
            asset.value if isinstance(asset, AssetClass) else str(asset)
            for asset in self.asset_classes
        }
        registered_data_capabilities = {
            definition.required_capability_id: definition
            for definition in MARKET_DATA_OBJECT_REGISTRY.values()
        }
        for capability in self.data_capabilities:
            definition = registered_data_capabilities.get(capability)
            if definition is None:
                raise UnifiedRuntimeContractError(
                    f"unregistered adapter data capability: {capability}"
                )
            if not expected_assets.intersection(definition.allowed_asset_classes):
                raise UnifiedRuntimeContractError(
                    f"adapter data capability {capability} has no compatible assetClass"
                )
        for field_name, mapping in (
            ("quantityPrecisionByAsset", self.quantity_precision_by_asset),
            ("pricePrecisionByAsset", self.price_precision_by_asset),
        ):
            if set(mapping) != expected_assets:
                raise UnifiedRuntimeContractError(
                    f"{field_name} must exactly cover assetClasses"
                )
            if any(isinstance(value, bool) or value < 0 for value in mapping.values()):
                raise UnifiedRuntimeContractError(
                    f"{field_name} values must be non-negative integers"
                )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"manifestHash"},
        )
        if self.manifest_hash is not None and self.manifest_hash != expected_hash:
            raise UnifiedRuntimeContractError("manifestHash does not match adapter manifest")
        return self

    def with_computed_hash(self) -> "AdapterCapabilityManifestV2":
        return self.model_copy(
            update={
                "manifest_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"manifestHash"},
                )
            }
        )


class AdapterCertificationEvidenceV1(UnifiedRuntimeModel):
    schema_version: Literal["adapter-certification-evidence.v1"] = Field(alias="schemaVersion")
    certification_id: str = Field(alias="certificationId")
    adapter_id: str = Field(alias="adapterId")
    manifest_hash: str = Field(alias="manifestHash")
    mode: Literal["MOCK_ONLY"]
    environment: Literal["SIMULATED"]
    passed_scenarios: list[str] = Field(alias="passedScenarios")
    certified_at: str = Field(alias="certifiedAt")
    evidence_hash: str | None = Field(default=None, alias="evidenceHash")

    @field_validator("certification_id", "adapter_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("manifest_hash", "evidence_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("passed_scenarios")
    @classmethod
    def _validate_scenarios(cls, value: list[str]) -> list[str]:
        normalized = sorted(_require_identifier(item, "passedScenarios") for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("passedScenarios must be unique")
        return normalized

    @field_validator("certified_at", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_evidence(self) -> "AdapterCertificationEvidenceV1":
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"evidenceHash", "certifiedAt"},
        )
        if self.evidence_hash is not None and self.evidence_hash != expected_hash:
            raise UnifiedRuntimeContractError("evidenceHash does not match certification evidence")
        return self


def certify_u5_mock_adapter(
    manifest: AdapterCapabilityManifestV2,
    *,
    passed_scenarios: list[str],
    certified_at: Any,
) -> AdapterCertificationEvidenceV1:
    if not manifest.mock_only or manifest.environment != "SIMULATED":
        raise UnifiedRuntimeContractError(
            "U5 certification accepts only mock-only SIMULATED adapters"
        )
    missing_manifest_features: list[str] = []
    if not manifest.supports_partial_fills:
        missing_manifest_features.append("supportsPartialFills")
    if not manifest.supports_cancel:
        missing_manifest_features.append("supportsCancel")
    if not manifest.supports_replace:
        missing_manifest_features.append("supportsReplace")
    missing_reconciliation = sorted(
        {"positions", "balances"} - set(manifest.reconciliation_capabilities)
    )
    if missing_reconciliation:
        missing_manifest_features.append(
            "reconciliationCapabilities:" + ",".join(missing_reconciliation)
        )
    if missing_manifest_features:
        raise UnifiedRuntimeContractError(
            "mock adapter manifest cannot support required certification scenarios: "
            + ", ".join(missing_manifest_features)
        )
    hashed_manifest = manifest.with_computed_hash()
    scenarios = set(passed_scenarios)
    missing = sorted(_REQUIRED_MOCK_SCENARIOS - scenarios)
    if missing:
        raise UnifiedRuntimeContractError(
            f"mock adapter certification is missing scenarios: {', '.join(missing)}"
        )
    evidence = AdapterCertificationEvidenceV1(
        schemaVersion="adapter-certification-evidence.v1",
        certificationId=f"certification:{manifest.adapter_id}:{manifest.adapter_version}",
        adapterId=manifest.adapter_id,
        manifestHash=hashed_manifest.manifest_hash,
        mode="MOCK_ONLY",
        environment="SIMULATED",
        passedScenarios=sorted(scenarios),
        certifiedAt=certified_at,
    )
    return evidence.model_copy(
        update={
            "evidence_hash": compute_runtime_contract_hash(
                evidence,
                exclude_root_fields={"evidenceHash", "certifiedAt"},
            )
        }
    )
