"""U5 market-data object registry and fail-closed compatibility validation."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .unified_runtime import (
    AssetClass,
    InstrumentRefV1,
    MarketDataSubscriptionV2,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_decimal_string,
    canonical_runtime_payload,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
    validate_u5_instrument_identity,
)

MarketDataObjectType = Literal[
    "bars",
    "quote",
    "trade",
    "mark",
    "index",
    "funding",
    "option_chain",
    "greeks",
]

_FRESHNESS_PATTERN = re.compile(r"^(?:PT([1-9][0-9]*)S|([1-9][0-9]*)([smhd]))$")
_FRESHNESS_MULTIPLIERS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_U5_ALIGNMENT_POLICIES = frozenset(
    {"event_time_backward", "primary_clock", "last_closed_bar"}
)


def _freshness_seconds(value: str) -> int:
    match = _FRESHNESS_PATTERN.fullmatch(str(value or "").strip())
    if match is None:
        raise UnifiedRuntimeContractError(
            "freshnessLimit must be a positive duration such as PT5S, 10m, 2h, or 2d"
        )
    iso_seconds, quantity, unit = match.groups()
    if iso_seconds is not None:
        return int(iso_seconds)
    return int(quantity) * _FRESHNESS_MULTIPLIERS[str(unit)]


class MarketDataObjectDefinitionV1(UnifiedRuntimeModel):
    schema_version: Literal["market-data-object-definition.v1"] = Field(alias="schemaVersion")
    object_type: MarketDataObjectType = Field(alias="objectType")
    object_schema_version: str = Field(alias="objectSchemaVersion")
    required_capability_id: str = Field(alias="requiredCapabilityId")
    allowed_asset_classes: list[AssetClass] = Field(alias="allowedAssetClasses", min_length=1)
    clock_policy: Literal["event_time_available_at_observed_at"] = Field(alias="clockPolicy")
    default_freshness_seconds: int = Field(alias="defaultFreshnessSeconds", gt=0)
    required_payload_fields: list[str] = Field(alias="requiredPayloadFields")
    decimal_payload_fields: list[str] = Field(default_factory=list, alias="decimalPayloadFields")

    @field_validator(
        "object_schema_version",
        "required_capability_id",
    )
    @classmethod
    def _validate_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator("required_payload_fields", "decimal_payload_fields")
    @classmethod
    def _validate_payload_fields(cls, value: list[str], info: Any) -> list[str]:
        normalized = [_require_identifier(item, info.field_name) for item in value]
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError(f"{info.field_name} must contain unique fields")
        return normalized

    @model_validator(mode="after")
    def _validate_definition(self) -> "MarketDataObjectDefinitionV1":
        if len(set(self.allowed_asset_classes)) != len(self.allowed_asset_classes):
            raise UnifiedRuntimeContractError("allowedAssetClasses must be unique")
        if not set(self.decimal_payload_fields).issubset(self.required_payload_fields):
            raise UnifiedRuntimeContractError(
                "decimalPayloadFields must be included in requiredPayloadFields"
            )
        return self


def _definition(
    object_type: MarketDataObjectType,
    *,
    allowed: list[AssetClass],
    required: list[str],
    freshness_seconds: int,
    decimals: list[str] | None = None,
) -> MarketDataObjectDefinitionV1:
    return MarketDataObjectDefinitionV1(
        schemaVersion="market-data-object-definition.v1",
        objectType=object_type,
        objectSchemaVersion=f"market-data.{object_type}.v1",
        requiredCapabilityId=f"market_data.{object_type}.v1",
        allowedAssetClasses=allowed,
        clockPolicy="event_time_available_at_observed_at",
        defaultFreshnessSeconds=freshness_seconds,
        requiredPayloadFields=required,
        decimalPayloadFields=decimals or [],
    )


_ALL_ASSET_CLASSES = list(AssetClass)

MARKET_DATA_OBJECT_REGISTRY: dict[str, MarketDataObjectDefinitionV1] = {
    item.object_type: item
    for item in (
        _definition(
            "bars",
            allowed=_ALL_ASSET_CLASSES,
            required=["bars"],
            freshness_seconds=300,
        ),
        _definition(
            "quote",
            allowed=_ALL_ASSET_CLASSES,
            required=["bidDecimal", "askDecimal"],
            freshness_seconds=30,
            decimals=["bidDecimal", "askDecimal"],
        ),
        _definition(
            "trade",
            allowed=_ALL_ASSET_CLASSES,
            required=["priceDecimal", "quantityDecimal"],
            freshness_seconds=30,
            decimals=["priceDecimal", "quantityDecimal"],
        ),
        _definition(
            "mark",
            allowed=[AssetClass.CRYPTO_PERPETUAL],
            required=["markPriceDecimal"],
            freshness_seconds=5,
            decimals=["markPriceDecimal"],
        ),
        _definition(
            "index",
            allowed=[AssetClass.CRYPTO_PERPETUAL],
            required=["indexPriceDecimal"],
            freshness_seconds=10,
            decimals=["indexPriceDecimal"],
        ),
        _definition(
            "funding",
            allowed=[AssetClass.CRYPTO_PERPETUAL],
            required=["fundingRateDecimal", "nextFundingTime"],
            freshness_seconds=60,
            decimals=["fundingRateDecimal"],
        ),
        _definition(
            "option_chain",
            allowed=[AssetClass.EQUITY, AssetClass.FUTURE, AssetClass.OPTION],
            required=["contracts"],
            freshness_seconds=60,
        ),
        _definition(
            "greeks",
            allowed=[AssetClass.OPTION],
            freshness_seconds=60,
            required=[
                "deltaDecimal",
                "gammaDecimal",
                "thetaDecimal",
                "vegaDecimal",
                "impliedVolatilityDecimal",
            ],
            decimals=[
                "deltaDecimal",
                "gammaDecimal",
                "thetaDecimal",
                "vegaDecimal",
                "impliedVolatilityDecimal",
            ],
        ),
    )
}


class MarketDataObjectEnvelopeV1(UnifiedRuntimeModel):
    schema_version: Literal["market-data-object-envelope.v1"] = Field(alias="schemaVersion")
    object_type: MarketDataObjectType = Field(alias="objectType")
    object_schema_version: str = Field(alias="objectSchemaVersion")
    instrument_id: str = Field(alias="instrumentId")
    related_instrument_id: str | None = Field(default=None, alias="relatedInstrumentId")
    market_data_target_id: str | None = Field(default=None, alias="marketDataTargetId")
    sequence: int | None = Field(default=None, ge=1)
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")
    observed_at: str = Field(alias="observedAt")
    source: str | None = None
    metadata_hash: str | None = Field(default=None, alias="metadataHash")
    payload: dict[str, Any]
    object_hash: str | None = Field(default=None, alias="objectHash")

    @field_validator("instrument_id", "related_instrument_id", "market_data_target_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("object_schema_version")
    @classmethod
    def _validate_schema_version(cls, value: str) -> str:
        return _require_text(value, "objectSchemaVersion")

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str | None) -> str | None:
        return None if value is None else _require_text(value, "source")

    @field_validator("metadata_hash", mode="before")
    @classmethod
    def _validate_metadata_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "metadataHash")

    @field_validator("event_time", "available_at", "observed_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("object_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "objectHash")

    @model_validator(mode="after")
    def _validate_envelope(self) -> "MarketDataObjectEnvelopeV1":
        event_time = parse_utc_datetime(self.event_time)
        available_at = parse_utc_datetime(self.available_at)
        observed_at = parse_utc_datetime(self.observed_at)
        if not event_time <= available_at <= observed_at:
            raise UnifiedRuntimeContractError(
                "market data object clock must satisfy eventTime <= availableAt <= observedAt"
            )
        if self.object_type in {"mark", "index", "funding"} and (
            self.source is None or self.metadata_hash is None
        ):
            raise UnifiedRuntimeContractError(
                "mark/index/funding objects require source and metadataHash"
            )
        perpetual_payload_fields = {
            "mark": ("markPriceDecimal",),
            "index": ("indexPriceDecimal",),
            "funding": ("fundingRateDecimal", "nextFundingTime"),
        }
        required = perpetual_payload_fields.get(self.object_type, ())
        missing = [name for name in required if name not in self.payload]
        if missing:
            raise UnifiedRuntimeContractError(
                "market data object payload is missing required fields: "
                + ", ".join(missing)
            )
        decimal_fields = {
            "mark": ("markPriceDecimal",),
            "index": ("indexPriceDecimal",),
            "funding": ("fundingRateDecimal",),
        }.get(self.object_type, ())
        for field_name in decimal_fields:
            value = self.payload[field_name]
            canonical = canonical_decimal_string(value)
            if not isinstance(value, str) or value != canonical:
                raise UnifiedRuntimeContractError(
                    f"market data payload field {field_name} must be a canonical Decimal string"
                )
            if self.object_type in {"mark", "index"} and Decimal(value) <= 0:
                raise UnifiedRuntimeContractError(
                    f"market data payload field {field_name} must be positive"
                )
        if self.object_type == "funding":
            next_funding = parse_utc_datetime(self.payload["nextFundingTime"])
            if not event_time < next_funding <= event_time + timedelta(hours=24):
                raise UnifiedRuntimeContractError(
                    "nextFundingTime must be after eventTime and within 24 hours"
                )
        canonical_runtime_payload(self.payload)
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"objectHash"},
        )
        if self.object_hash is not None and self.object_hash != expected_hash:
            raise UnifiedRuntimeContractError("objectHash does not match market data object")
        return self

    def with_computed_hash(self) -> "MarketDataObjectEnvelopeV1":
        object_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"objectHash"},
        )
        return self.model_copy(update={"object_hash": object_hash})


def get_market_data_object_definition(
    object_type: str,
) -> MarketDataObjectDefinitionV1:
    definition = MARKET_DATA_OBJECT_REGISTRY.get(str(object_type or "").strip())
    if definition is None:
        raise UnifiedRuntimeContractError(
            f"unregistered market data object type: {object_type!r}"
        )
    return definition


def validate_market_data_object_contract(
    *,
    instrument: InstrumentRefV1,
    subscription: MarketDataSubscriptionV2,
    envelope: MarketDataObjectEnvelopeV1,
) -> MarketDataObjectDefinitionV1:
    """Validate U5 asset/data capability compatibility without enabling execution."""

    definition = validate_market_data_subscription_contract(
        instrument=instrument,
        subscription=subscription,
    )
    if instrument.instrument_id != subscription.instrument_id:
        raise UnifiedRuntimeContractError(
            "subscription instrumentId does not match InstrumentRef"
        )
    if envelope.instrument_id != instrument.instrument_id:
        raise UnifiedRuntimeContractError(
            "market data object instrumentId does not match InstrumentRef"
        )
    if envelope.object_type != subscription.data_type:
        raise UnifiedRuntimeContractError(
            "market data object type does not match subscription dataType"
        )
    if envelope.object_schema_version != definition.object_schema_version:
        raise UnifiedRuntimeContractError(
            "market data object schema version does not match object registry"
        )
    if (
        instrument.asset_class == AssetClass.CRYPTO_PERPETUAL
        and envelope.object_type in {"mark", "index", "funding"}
        and (envelope.market_data_target_id is None or envelope.sequence is None)
    ):
        raise UnifiedRuntimeContractError(
            "perpetual mark/index/funding objects require marketDataTargetId and sequence"
        )
    missing = [
        field_name
        for field_name in definition.required_payload_fields
        if field_name not in envelope.payload
    ]
    if missing:
        raise UnifiedRuntimeContractError(
            f"market data object payload is missing required fields: {', '.join(missing)}"
        )
    for field_name in definition.decimal_payload_fields:
        value = envelope.payload[field_name]
        canonical = canonical_decimal_string(value)
        if not isinstance(value, str) or value != canonical:
            raise UnifiedRuntimeContractError(
                f"market data payload field {field_name} must be a canonical Decimal string"
            )
    if envelope.object_type == "funding":
        canonical_utc_timestamp(envelope.payload["nextFundingTime"])
    if envelope.object_type == "option_chain":
        contracts = envelope.payload["contracts"]
        if not isinstance(contracts, list) or not contracts:
            raise UnifiedRuntimeContractError(
                "option_chain payload contracts must be a non-empty list"
            )
        if instrument.asset_class == AssetClass.OPTION:
            if envelope.related_instrument_id != instrument.underlying_instrument_id:
                raise UnifiedRuntimeContractError(
                    "OPTION chain objects must identify the underlying instrument"
                )
    if envelope.object_type == "greeks":
        if envelope.related_instrument_id != instrument.underlying_instrument_id:
            raise UnifiedRuntimeContractError(
                "Greeks objects must identify the option underlying instrument"
            )
    return definition


def validate_market_data_subscription_contract(
    *,
    instrument: InstrumentRefV1,
    subscription: MarketDataSubscriptionV2,
) -> MarketDataObjectDefinitionV1:
    validate_u5_instrument_identity(instrument)
    definition = get_market_data_object_definition(subscription.data_type)
    if instrument.instrument_id != subscription.instrument_id:
        raise UnifiedRuntimeContractError(
            "subscription instrumentId does not match InstrumentRef"
        )
    if subscription.object_schema_version != definition.object_schema_version:
        raise UnifiedRuntimeContractError(
            "subscription objectSchemaVersion does not match object registry"
        )
    if subscription.required_capability_id != definition.required_capability_id:
        raise UnifiedRuntimeContractError(
            "subscription requiredCapabilityId does not match object registry"
        )
    if _freshness_seconds(subscription.freshness_limit) > definition.default_freshness_seconds:
        raise UnifiedRuntimeContractError(
            "subscription freshnessLimit exceeds the object registry default"
        )
    if subscription.alignment_policy not in _U5_ALIGNMENT_POLICIES:
        raise UnifiedRuntimeContractError(
            "subscription alignmentPolicy is not registered for U5"
        )
    if instrument.asset_class not in definition.allowed_asset_classes:
        raise UnifiedRuntimeContractError(
            f"{subscription.data_type} is not supported for asset class {instrument.asset_class}"
        )
    if subscription.data_type != "bars" and subscription.timeframe is not None:
        raise UnifiedRuntimeContractError(
            "non-bars U5 subscriptions must not declare timeframe"
        )
    return definition


def market_data_object_registry_payload() -> list[dict[str, Any]]:
    return [
        definition.model_dump(by_alias=True, mode="json")
        for _, definition in sorted(MARKET_DATA_OBJECT_REGISTRY.items())
    ]
