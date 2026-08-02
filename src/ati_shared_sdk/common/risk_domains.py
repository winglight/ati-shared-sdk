"""U5 versioned risk-domain registry and required-data freshness gate."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal, Mapping

from pydantic import Field, field_validator, model_validator

from .schemas.unified_runtime import (
    AssetClass,
    InstrumentRefV1,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_text,
    canonical_utc_timestamp,
    parse_utc_datetime,
    validate_u5_instrument_identity,
)

RiskDomainId = Literal[
    "legacy_us_equity_future",
    "crypto_spot_24x7",
    "crypto_perpetual_24x7",
    "us_option",
]


class RiskDomainDefinitionV1(UnifiedRuntimeModel):
    schema_version: Literal["risk-domain-definition.v1"] = Field(alias="schemaVersion")
    domain_id: RiskDomainId = Field(alias="domainId")
    domain_version: str = Field(alias="domainVersion")
    asset_classes: list[AssetClass] = Field(alias="assetClasses", min_length=1)
    calendar_id: str = Field(alias="calendarId")
    day_boundary_timezone: str = Field(alias="dayBoundaryTimezone")
    valuation_currency_policy: str = Field(alias="valuationCurrencyPolicy")
    margin_model_id: str = Field(alias="marginModelId")
    risk_evaluator_capability_id: str = Field(alias="riskEvaluatorCapabilityId")
    required_data_freshness_seconds: dict[str, int] = Field(alias="requiredDataFreshnessSeconds")

    @field_validator(
        "domain_version",
        "calendar_id",
        "day_boundary_timezone",
        "valuation_currency_policy",
        "margin_model_id",
        "risk_evaluator_capability_id",
    )
    @classmethod
    def _validate_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator("required_data_freshness_seconds")
    @classmethod
    def _validate_freshness(cls, value: dict[str, int]) -> dict[str, int]:
        for data_type, seconds in value.items():
            _require_identifier(data_type, "requiredDataFreshnessSeconds key")
            if isinstance(seconds, bool) or seconds <= 0:
                raise UnifiedRuntimeContractError(
                    "required data freshness must be positive integer seconds"
                )
        return value

    @model_validator(mode="after")
    def _validate_assets(self) -> "RiskDomainDefinitionV1":
        if len(set(self.asset_classes)) != len(self.asset_classes):
            raise UnifiedRuntimeContractError("risk domain assetClasses must be unique")
        return self


RISK_DOMAIN_REGISTRY: dict[str, RiskDomainDefinitionV1] = {
    item.domain_id: item
    for item in (
        RiskDomainDefinitionV1(
            schemaVersion="risk-domain-definition.v1",
            domainId="legacy_us_equity_future",
            domainVersion="1",
            assetClasses=[AssetClass.EQUITY, AssetClass.FUTURE],
            calendarId="LEGACY_EXCHANGE_CALENDAR",
            dayBoundaryTimezone="America/New_York",
            valuationCurrencyPolicy="instrument_settlement_currency",
            marginModelId="legacy.margin.v1",
            riskEvaluatorCapabilityId="risk.legacy_equity_future.v1",
            requiredDataFreshnessSeconds={"quote": 30},
        ),
        RiskDomainDefinitionV1(
            schemaVersion="risk-domain-definition.v1",
            domainId="crypto_spot_24x7",
            domainVersion="1",
            assetClasses=[AssetClass.CRYPTO_SPOT],
            calendarId="CRYPTO_24X7",
            dayBoundaryTimezone="UTC",
            valuationCurrencyPolicy="instrument_settlement_currency",
            marginModelId="crypto.spot.cash.v1",
            riskEvaluatorCapabilityId="risk.crypto_spot.v1",
            requiredDataFreshnessSeconds={"quote": 10, "trade": 30},
        ),
        RiskDomainDefinitionV1(
            schemaVersion="risk-domain-definition.v1",
            domainId="crypto_perpetual_24x7",
            domainVersion="1",
            assetClasses=[AssetClass.CRYPTO_PERPETUAL],
            calendarId="CRYPTO_24X7",
            dayBoundaryTimezone="UTC",
            valuationCurrencyPolicy="instrument_settlement_currency",
            marginModelId="crypto.perpetual.margin.v1",
            riskEvaluatorCapabilityId="risk.crypto_perpetual.v1",
            requiredDataFreshnessSeconds={"mark": 5, "index": 10, "funding": 28800},
        ),
        RiskDomainDefinitionV1(
            schemaVersion="risk-domain-definition.v1",
            domainId="us_option",
            domainVersion="1",
            assetClasses=[AssetClass.OPTION],
            calendarId="US_EQUITY_OPTIONS",
            dayBoundaryTimezone="America/New_York",
            valuationCurrencyPolicy="instrument_settlement_currency",
            marginModelId="option.greeks.margin.v1",
            riskEvaluatorCapabilityId="risk.us_option.v1",
            requiredDataFreshnessSeconds={"quote": 30, "greeks": 60},
        ),
    )
}


class RiskDomainDataDecisionV1(UnifiedRuntimeModel):
    schema_version: Literal["risk-domain-data-decision.v1"] = Field(alias="schemaVersion")
    domain_id: RiskDomainId = Field(alias="domainId")
    instrument_id: str = Field(alias="instrumentId")
    decision: Literal["ALLOW", "ALLOW_REDUCE_ONLY", "BLOCK"]
    risk_increasing: bool = Field(alias="riskIncreasing")
    missing_data_types: list[str] = Field(alias="missingDataTypes")
    stale_data_types: list[str] = Field(alias="staleDataTypes")
    evaluated_at: str = Field(alias="evaluatedAt")

    @field_validator("instrument_id")
    @classmethod
    def _validate_instrument_id(cls, value: str) -> str:
        return _require_identifier(value, "instrumentId")

    @field_validator("evaluated_at", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)


def get_risk_domain(domain_id: str) -> RiskDomainDefinitionV1:
    domain = RISK_DOMAIN_REGISTRY.get(str(domain_id or "").strip())
    if domain is None:
        raise UnifiedRuntimeContractError(f"unregistered risk domain: {domain_id!r}")
    return domain


def evaluate_risk_domain_data_gate(
    *,
    domain_id: str,
    instrument: InstrumentRefV1,
    data_available_at: Mapping[str, Any],
    evaluated_at: Any,
    risk_increasing: bool,
) -> RiskDomainDataDecisionV1:
    validate_u5_instrument_identity(instrument)
    domain = get_risk_domain(domain_id)
    if instrument.asset_class not in domain.asset_classes:
        raise UnifiedRuntimeContractError(
            f"risk domain {domain.domain_id} does not support {instrument.asset_class}"
        )
    evaluated_timestamp = canonical_utc_timestamp(evaluated_at)
    evaluated_datetime = parse_utc_datetime(evaluated_timestamp)
    missing: list[str] = []
    stale: list[str] = []
    for data_type, max_age_seconds in domain.required_data_freshness_seconds.items():
        available_at = data_available_at.get(data_type)
        if available_at is None:
            missing.append(data_type)
            continue
        available_datetime = parse_utc_datetime(available_at)
        if available_datetime > evaluated_datetime:
            raise UnifiedRuntimeContractError(
                f"required data {data_type} cannot be available after evaluatedAt"
            )
        if evaluated_datetime - available_datetime > timedelta(seconds=max_age_seconds):
            stale.append(data_type)
    if not missing and not stale:
        decision = "ALLOW"
    elif risk_increasing:
        decision = "BLOCK"
    else:
        decision = "ALLOW_REDUCE_ONLY"
    return RiskDomainDataDecisionV1(
        schemaVersion="risk-domain-data-decision.v1",
        domainId=domain.domain_id,
        instrumentId=instrument.instrument_id,
        decision=decision,
        riskIncreasing=risk_increasing,
        missingDataTypes=sorted(missing),
        staleDataTypes=sorted(stale),
        evaluatedAt=evaluated_timestamp,
    )


def risk_domain_registry_payload() -> list[dict[str, Any]]:
    return [
        definition.model_dump(by_alias=True, mode="json")
        for _, definition in sorted(RISK_DOMAIN_REGISTRY.items())
    ]

