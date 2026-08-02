"""Optional unified-runtime identity, data, and manifest contracts.

These DTOs are shadow-only.  They do not replace the legacy workflow, intent,
order, or broker schemas and deliberately contain no broker credentials or
native order parameters.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$")
_DECIMAL_FIELDS = {
    "contract_multiplier",
    "tick_size",
    "quantity_step",
    "minimum_quantity",
    "minimum_notional",
    "strike",
}


class UnifiedRuntimeContractError(ValueError):
    """Raised when a value cannot be represented canonically."""


class AssetClass(str, Enum):
    EQUITY = "EQUITY"
    FUTURE = "FUTURE"
    OPTION = "OPTION"
    CRYPTO_SPOT = "CRYPTO_SPOT"
    CRYPTO_PERPETUAL = "CRYPTO_PERPETUAL"


class UnifiedRuntimeModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", use_enum_values=True)


def canonical_decimal_string(value: Any) -> str:
    """Return a non-exponent decimal string without accepting binary floats."""

    if isinstance(value, bool) or isinstance(value, float):
        raise UnifiedRuntimeContractError("decimal values must not be bool or float")
    if not isinstance(value, (str, int, Decimal)):
        raise UnifiedRuntimeContractError("decimal values must be strings, integers, or Decimal")
    token = str(value).strip()
    if not token:
        raise UnifiedRuntimeContractError("decimal values must not be empty")
    try:
        parsed = Decimal(token)
    except InvalidOperation as exc:
        raise UnifiedRuntimeContractError(f"invalid decimal value: {value!r}") from exc
    if not parsed.is_finite():
        raise UnifiedRuntimeContractError("decimal values must be finite")
    rendered = format(parsed, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    if rendered in {"", "-0"}:
        return "0"
    return rendered


def parse_utc_datetime(value: Any) -> datetime:
    """Parse an aware ISO timestamp and normalize it to UTC."""

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        token = value.strip()
        try:
            parsed = datetime.fromisoformat(token[:-1] + "+00:00" if token.endswith("Z") else token)
        except ValueError as exc:
            raise UnifiedRuntimeContractError(f"invalid ISO timestamp: {value!r}") from exc
    else:
        raise UnifiedRuntimeContractError("timestamp must be an ISO string or datetime")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise UnifiedRuntimeContractError("timestamp must include a UTC offset")
    return parsed.astimezone(UTC)


def canonical_utc_timestamp(value: Any) -> str:
    """Normalize an aware ISO timestamp to a stable UTC representation."""

    normalized = parse_utc_datetime(value)
    timespec = "microseconds" if normalized.microsecond else "seconds"
    return normalized.isoformat(timespec=timespec).replace("+00:00", "Z")


def _canonicalize(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _canonicalize(value.model_dump(by_alias=True, exclude_none=True, mode="json"))
    if isinstance(value, Mapping):
        return {str(key): _canonicalize(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_canonicalize(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return canonical_decimal_string(value)
    if isinstance(value, float):
        raise UnifiedRuntimeContractError("canonical payloads must not contain floats")
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise UnifiedRuntimeContractError(f"unsupported canonical payload value: {type(value).__name__}")


def canonical_runtime_payload(
    value: Any,
    *,
    exclude_root_fields: set[str] | None = None,
) -> dict[str, Any] | list[Any] | str | int | bool | None:
    """Build the deterministic JSON-compatible representation for hashing."""

    payload = _canonicalize(value)
    if isinstance(payload, dict) and exclude_root_fields:
        payload = {key: item for key, item in payload.items() if key not in exclude_root_fields}
    return payload


def canonical_runtime_json(value: Any, *, exclude_root_fields: set[str] | None = None) -> str:
    payload = canonical_runtime_payload(value, exclude_root_fields=exclude_root_fields)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def compute_runtime_contract_hash(value: Any, *, exclude_root_fields: set[str] | None = None) -> str:
    rendered = canonical_runtime_json(value, exclude_root_fields=exclude_root_fields)
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _require_identifier(value: Any, field_name: str) -> str:
    token = str(value or "").strip()
    if not token or not _IDENTIFIER_PATTERN.fullmatch(token):
        raise UnifiedRuntimeContractError(f"{field_name} must be a non-empty stable identifier")
    return token


def _require_sha256(value: Any, field_name: str) -> str:
    token = str(value or "").strip().lower()
    if not _SHA256_PATTERN.fullmatch(token):
        raise UnifiedRuntimeContractError(f"{field_name} must be a lowercase SHA-256 digest")
    return token


def _require_text(value: Any, field_name: str) -> str:
    token = str(value or "").strip()
    if not token:
        raise UnifiedRuntimeContractError(f"{field_name} must not be empty")
    return token


class InstrumentRefV1(UnifiedRuntimeModel):
    schema_version: Literal["instrument.v1"] = Field(alias="schemaVersion")
    instrument_id: str = Field(alias="instrumentId")
    asset_class: AssetClass = Field(alias="assetClass")
    display_symbol: str = Field(alias="displaySymbol")
    root_symbol: str | None = Field(default=None, alias="rootSymbol")
    contract_symbol: str | None = Field(default=None, alias="contractSymbol")
    roll_policy_id: str | None = Field(default=None, alias="rollPolicyId")
    venue: str
    base_currency: str | None = Field(default=None, alias="baseCurrency")
    quote_currency: str = Field(alias="quoteCurrency")
    settlement_currency: str = Field(alias="settlementCurrency")
    underlying_instrument_id: str | None = Field(default=None, alias="underlyingInstrumentId")
    expiry: str | None = None
    strike: str | None = None
    option_right: Literal["CALL", "PUT"] | None = Field(default=None, alias="optionRight")
    option_style: Literal["AMERICAN", "EUROPEAN"] | None = Field(default=None, alias="optionStyle")
    perpetual_contract_kind: Literal["LINEAR", "INVERSE"] | None = Field(
        default=None,
        alias="perpetualContractKind",
    )
    contract_multiplier: str = Field(alias="contractMultiplier")
    tick_size: str = Field(alias="tickSize")
    quantity_step: str = Field(alias="quantityStep")
    minimum_quantity: str = Field(alias="minimumQuantity")
    minimum_notional: str | None = Field(default=None, alias="minimumNotional")
    trading_calendar_id: str = Field(alias="tradingCalendarId")
    valuation_policy_id: str = Field(alias="valuationPolicyId")
    metadata_version: int = Field(alias="metadataVersion", ge=1)

    @field_validator("instrument_id", "underlying_instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "display_symbol",
        "venue",
        "quote_currency",
        "settlement_currency",
        "trading_calendar_id",
        "valuation_policy_id",
    )
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator("contract_symbol", "roll_policy_id")
    @classmethod
    def _validate_optional_text(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_text(value, info.field_name)

    @field_validator(*_DECIMAL_FIELDS, mode="before", check_fields=False)
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @field_validator("contract_multiplier", "tick_size", "quantity_step", "minimum_quantity", "strike")
    @classmethod
    def _require_positive_decimals(cls, value: str | None) -> str | None:
        if value is not None and Decimal(value) <= 0:
            raise UnifiedRuntimeContractError("decimal value must be greater than zero")
        return value

    @field_validator("minimum_notional")
    @classmethod
    def _require_non_negative_decimal(cls, value: str | None) -> str | None:
        if value is not None and Decimal(value) < 0:
            raise UnifiedRuntimeContractError("minimumNotional must not be negative")
        return value

    @model_validator(mode="after")
    def _validate_asset_identity(self) -> "InstrumentRefV1":
        if self.asset_class == AssetClass.FUTURE and (not self.root_symbol or not self.expiry):
            raise UnifiedRuntimeContractError("FUTURE instruments require rootSymbol and expiry")
        if self.asset_class == AssetClass.OPTION:
            required = (self.underlying_instrument_id, self.expiry, self.strike, self.option_right, self.option_style)
            if any(item is None for item in required):
                raise UnifiedRuntimeContractError(
                    "OPTION instruments require underlyingInstrumentId, expiry, strike, optionRight, and optionStyle"
                )
        if self.asset_class in {AssetClass.CRYPTO_SPOT, AssetClass.CRYPTO_PERPETUAL} and not self.base_currency:
            raise UnifiedRuntimeContractError("crypto instruments require baseCurrency")
        return self


def validate_u5_instrument_identity(instrument: InstrumentRefV1) -> InstrumentRefV1:
    """Apply U5 asset-specific identity requirements without changing legacy V1 reads."""

    if instrument.asset_class == AssetClass.FUTURE:
        if not instrument.contract_symbol or not instrument.roll_policy_id:
            raise UnifiedRuntimeContractError(
                "U5 FUTURE identity requires contractSymbol and rollPolicyId"
            )
        if instrument.perpetual_contract_kind is not None:
            raise UnifiedRuntimeContractError(
                "FUTURE identity must not declare perpetualContractKind"
            )
    elif instrument.asset_class == AssetClass.CRYPTO_SPOT:
        if instrument.perpetual_contract_kind is not None:
            raise UnifiedRuntimeContractError(
                "CRYPTO_SPOT identity must not declare perpetualContractKind"
            )
        if instrument.contract_symbol or instrument.roll_policy_id:
            raise UnifiedRuntimeContractError(
                "CRYPTO_SPOT identity must not declare future contract or roll fields"
            )
    elif instrument.asset_class == AssetClass.CRYPTO_PERPETUAL:
        if instrument.perpetual_contract_kind is None:
            raise UnifiedRuntimeContractError(
                "U5 CRYPTO_PERPETUAL identity requires perpetualContractKind"
            )
        if instrument.contract_symbol or instrument.roll_policy_id:
            raise UnifiedRuntimeContractError(
                "CRYPTO_PERPETUAL identity must not declare future contract or roll fields"
            )
    elif instrument.asset_class == AssetClass.OPTION:
        if instrument.contract_symbol or instrument.roll_policy_id:
            raise UnifiedRuntimeContractError(
                "OPTION identity must not declare future contract or roll fields"
            )
        if instrument.perpetual_contract_kind is not None:
            raise UnifiedRuntimeContractError(
                "OPTION identity must not declare perpetualContractKind"
            )
    elif any(
        value is not None
        for value in (
            instrument.contract_symbol,
            instrument.roll_policy_id,
            instrument.perpetual_contract_kind,
        )
    ):
        raise UnifiedRuntimeContractError(
            "EQUITY identity must not declare future or perpetual fields"
        )
    return instrument


class InstrumentBindingSnapshotV1(UnifiedRuntimeModel):
    schema_version: Literal["instrument-binding-snapshot.v1"] = Field(
        alias="schemaVersion",
    )
    binding_id: str = Field(alias="bindingId")
    instrument_id: str = Field(alias="instrumentId")
    execution_target_id: str | None = Field(default=None, alias="executionTargetId")
    market_data_target_id: str | None = Field(default=None, alias="marketDataTargetId")
    adapter_id: str = Field(alias="adapterId")
    broker_symbol: str = Field(alias="brokerSymbol")
    native_instrument_id: str | None = Field(default=None, alias="nativeInstrumentId")
    metadata_version: int = Field(alias="metadataVersion", ge=1)
    capability_hash: str = Field(alias="capabilityHash")
    resolved_at: str = Field(alias="resolvedAt")
    expires_at: str | None = Field(default=None, alias="expiresAt")

    @field_validator(
        "binding_id",
        "instrument_id",
        "execution_target_id",
        "market_data_target_id",
        "adapter_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("capability_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str:
        return _require_sha256(value, "capabilityHash")

    @field_validator("broker_symbol")
    @classmethod
    def _validate_broker_symbol(cls, value: str) -> str:
        return _require_text(value, "brokerSymbol")

    @field_validator("resolved_at", "expires_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str | None:
        return None if value is None else canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_targets_and_expiry(self) -> "InstrumentBindingSnapshotV1":
        if not self.execution_target_id and not self.market_data_target_id:
            raise UnifiedRuntimeContractError(
                "binding snapshot requires executionTargetId or marketDataTargetId"
            )
        if self.expires_at and self.expires_at <= self.resolved_at:
            raise UnifiedRuntimeContractError("expiresAt must be later than resolvedAt")
        return self


class MarketDataSubscriptionV2(UnifiedRuntimeModel):
    """A single, explicit instrument/data-type observation request."""

    schema_version: Literal["market-data-subscription.v2"] = Field(alias="schemaVersion")
    subscription_id: str = Field(alias="subscriptionId")
    instrument_id: str = Field(alias="instrumentId")
    role: Literal["primary", "reference", "context", "tradable"]
    data_type: Literal["bars", "quote", "trade", "mark", "index", "funding", "option_chain", "greeks"] = Field(
        alias="dataType"
    )
    object_schema_version: str | None = Field(default=None, alias="objectSchemaVersion")
    required_capability_id: str | None = Field(default=None, alias="requiredCapabilityId")
    timeframe: str | None = None
    price_field: str = Field(alias="priceField")
    calendar_id: str = Field(alias="calendarId")
    history_lookback: str | None = Field(default=None, alias="historyLookback")
    realtime_required: bool = Field(alias="realtimeRequired")
    freshness_limit: str = Field(alias="freshnessLimit")
    alignment_policy: str = Field(alias="alignmentPolicy")

    @field_validator("subscription_id", "instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("price_field", "calendar_id", "freshness_limit", "alignment_policy")
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator(
        "timeframe",
        "history_lookback",
        "object_schema_version",
        "required_capability_id",
    )
    @classmethod
    def _normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _require_text(value, "optional subscription text")

    @model_validator(mode="after")
    def _validate_timeframe(self) -> "MarketDataSubscriptionV2":
        if self.data_type == "bars" and self.timeframe is None:
            raise UnifiedRuntimeContractError("bars subscriptions require timeframe")
        return self


class StrategyUniverseV2(UnifiedRuntimeModel):
    """Separates readable, decision, and executable instruments."""

    schema_version: Literal["strategy-universe.v2"] = Field(alias="schemaVersion")
    observation_universe: list[str] = Field(alias="observationUniverse", min_length=1)
    decision_universe: list[str] = Field(alias="decisionUniverse", min_length=1)
    execution_universe: list[str] = Field(alias="executionUniverse", min_length=1)

    @field_validator("observation_universe", "decision_universe", "execution_universe")
    @classmethod
    def _validate_universe(cls, value: list[str], info: Any) -> list[str]:
        normalized = [_require_identifier(item, info.field_name) for item in value]
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError(f"{info.field_name} must contain unique instrumentIds")
        return normalized

    @model_validator(mode="after")
    def _validate_boundaries(self) -> "StrategyUniverseV2":
        observation = set(self.observation_universe)
        decision = set(self.decision_universe)
        execution = set(self.execution_universe)
        if not decision.issubset(observation):
            raise UnifiedRuntimeContractError("decisionUniverse must be a subset of observationUniverse")
        if not execution.issubset(decision):
            raise UnifiedRuntimeContractError("executionUniverse must be a subset of decisionUniverse")
        return self


class MultiAssetDataPlanV2(UnifiedRuntimeModel):
    """Versioned multi-asset observation/execution plan for U2."""

    schema_version: Literal["multi-asset-data-plan.v2"] = Field(alias="schemaVersion")
    execution_mode: Literal["single_asset", "basket"] = Field(
        default="single_asset",
        alias="executionMode",
    )
    universe: StrategyUniverseV2
    subscriptions: list[MarketDataSubscriptionV2] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_subscriptions(self) -> "MultiAssetDataPlanV2":
        execution_count = len(self.universe.execution_universe)
        if self.execution_mode == "single_asset" and execution_count != 1:
            raise UnifiedRuntimeContractError(
                "U2A requires exactly one executionUniverse instrument"
            )
        if self.execution_mode == "basket" and execution_count < 2:
            raise UnifiedRuntimeContractError(
                "basket executionMode requires at least two executionUniverse instruments"
            )
        subscription_ids = [item.subscription_id for item in self.subscriptions]
        if len(set(subscription_ids)) != len(subscription_ids):
            raise UnifiedRuntimeContractError("subscriptionId must be unique")
        identities = [
            (item.instrument_id, item.data_type, item.timeframe, item.price_field)
            for item in self.subscriptions
        ]
        if len(set(identities)) != len(identities):
            raise UnifiedRuntimeContractError(
                "subscriptions must be unique by instrumentId, dataType, timeframe, and priceField"
            )
        subscribed_instruments = {item.instrument_id for item in self.subscriptions}
        observation = set(self.universe.observation_universe)
        if subscribed_instruments != observation:
            raise UnifiedRuntimeContractError(
                "subscription instruments must exactly match observationUniverse"
            )
        primary = [item for item in self.subscriptions if item.role == "primary"]
        if len(primary) != 1:
            raise UnifiedRuntimeContractError("U2A requires exactly one primary subscription")
        if primary[0].instrument_id not in self.universe.execution_universe:
            raise UnifiedRuntimeContractError(
                "primary subscription instrument must belong to executionUniverse"
            )
        return self


class DataSnapshotManifestV1(UnifiedRuntimeModel):
    schema_version: Literal["data-snapshot-manifest.v1"] = Field(
        alias="schemaVersion",
    )
    snapshot_id: str = Field(alias="snapshotId")
    dataset_id: str = Field(alias="datasetId")
    dataset_version: str = Field(alias="datasetVersion")
    instrument_id: str = Field(alias="instrumentId")
    role: Literal["primary", "reference", "context", "tradable"]
    data_type: Literal["bars", "quote", "trade", "mark", "index", "funding", "option_chain", "greeks"] = Field(
        alias="dataType"
    )
    timeframe: str | None = None
    price_field: str = Field(alias="priceField")
    calendar_id: str = Field(alias="calendarId")
    history_lookback: str | None = Field(default=None, alias="historyLookback")
    boundary_semantics: Literal["left_closed_right_open"] = Field(alias="boundarySemantics")
    event_time_start: str = Field(alias="eventTimeStart")
    event_time_end_exclusive: str = Field(alias="eventTimeEndExclusive")
    available_at_start: str = Field(alias="availableAtStart")
    available_at_end: str = Field(alias="availableAtEnd")
    row_count: int = Field(alias="rowCount", ge=0)
    content_hash: str = Field(alias="contentHash")
    adjustment_policy: str = Field(alias="adjustmentPolicy")
    metadata_version: int = Field(alias="metadataVersion", ge=1)

    @field_validator("snapshot_id", "dataset_id", "instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str:
        return _require_sha256(value, "contentHash")

    @field_validator("dataset_version", "price_field", "calendar_id", "adjustment_policy")
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator(
        "event_time_start",
        "event_time_end_exclusive",
        "available_at_start",
        "available_at_end",
        mode="before",
    )
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_window(self) -> "DataSnapshotManifestV1":
        event_start = parse_utc_datetime(self.event_time_start)
        event_end = parse_utc_datetime(self.event_time_end_exclusive)
        available_start = parse_utc_datetime(self.available_at_start)
        available_end = parse_utc_datetime(self.available_at_end)
        if event_end <= event_start:
            raise UnifiedRuntimeContractError("eventTimeEndExclusive must be later than eventTimeStart")
        if available_end < available_start:
            raise UnifiedRuntimeContractError("availableAtEnd must not be earlier than availableAtStart")
        if available_start < event_start:
            raise UnifiedRuntimeContractError("availableAtStart must not be earlier than eventTimeStart")
        if available_end < event_end:
            raise UnifiedRuntimeContractError(
                "availableAtEnd must not be earlier than eventTimeEndExclusive"
            )
        if self.data_type == "bars" and not str(self.timeframe or "").strip():
            raise UnifiedRuntimeContractError("bars snapshots require timeframe")
        return self


class RunManifestV1(UnifiedRuntimeModel):
    schema_version: Literal["run-manifest.v1"] = Field(alias="schemaVersion")
    run_id: str = Field(alias="runId")
    environment: Literal["research", "backtest", "simulation", "paper", "live", "replay"]
    clock_mode: Literal["event_time", "wall_clock", "replay"] = Field(alias="clockMode")
    random_seed: int = Field(alias="randomSeed")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    strategy_spec_hash: str = Field(alias="strategySpecHash")
    workflow_engine_version: str = Field(alias="workflowEngineVersion")
    node_registry_version: str = Field(alias="nodeRegistryVersion")
    dataset_snapshot_ids: list[str] = Field(alias="datasetSnapshotIds", min_length=1)
    effective_runtime_plan_id: str = Field(alias="effectiveRuntimePlanId")
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    portfolio_model_version: str = Field(alias="portfolioModelVersion")
    risk_model_version: str = Field(alias="riskModelVersion")
    fee_profile_ref: str = Field(alias="feeProfileRef")
    cost_model_version: str = Field(alias="costModelVersion")
    fill_model_version: str = Field(alias="fillModelVersion")
    execution_model_version: str = Field(alias="executionModelVersion")
    instrument_metadata_versions: dict[str, int] = Field(alias="instrumentMetadataVersions", min_length=1)
    code_commits: dict[str, str] = Field(alias="codeCommits", min_length=1)
    shared_sdk_protocol_fingerprint: str = Field(alias="sharedSdkProtocolFingerprint")
    created_at: str = Field(alias="createdAt")
    manifest_hash: str | None = Field(default=None, alias="manifestHash")

    @field_validator(
        "run_id",
        "workflow_id",
        "effective_runtime_plan_id",
        "fee_profile_ref",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("dataset_snapshot_ids")
    @classmethod
    def _validate_snapshot_ids(cls, value: list[str]) -> list[str]:
        normalized = [_require_identifier(item, "datasetSnapshotIds") for item in value]
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("datasetSnapshotIds must be unique")
        return normalized

    @field_validator("instrument_metadata_versions")
    @classmethod
    def _validate_metadata_versions(cls, value: dict[str, int]) -> dict[str, int]:
        for instrument_id, version in value.items():
            _require_identifier(instrument_id, "instrumentMetadataVersions key")
            if isinstance(version, bool) or version < 1:
                raise UnifiedRuntimeContractError("instrument metadata versions must be positive integers")
        return value

    @field_validator(
        "strategy_spec_hash",
        "effective_runtime_plan_hash",
        "shared_sdk_protocol_fingerprint",
        "manifest_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        return _require_sha256(value, info.field_name)

    @field_validator("code_commits")
    @classmethod
    def _validate_commits(cls, value: dict[str, str]) -> dict[str, str]:
        for repository, commit in value.items():
            _require_identifier(repository, "codeCommits key")
            token = str(commit or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{40}", token):
                raise UnifiedRuntimeContractError("code commits must be full 40-character Git SHAs")
            value[repository] = token
        return value

    @field_validator("created_at", mode="before")
    @classmethod
    def _normalize_created_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator(
        "workflow_engine_version",
        "node_registry_version",
        "portfolio_model_version",
        "risk_model_version",
        "cost_model_version",
        "fill_model_version",
        "execution_model_version",
    )
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @model_validator(mode="after")
    def _verify_declared_manifest_hash(self) -> "RunManifestV1":
        if self.manifest_hash is not None and self.manifest_hash != self.compute_manifest_hash():
            raise UnifiedRuntimeContractError("manifestHash does not match canonical manifest content")
        return self

    def compute_manifest_hash(self) -> str:
        return compute_runtime_contract_hash(
            self,
            exclude_root_fields={"createdAt", "manifestHash"},
        )

    def with_computed_hash(self) -> "RunManifestV1":
        return self.model_copy(update={"manifest_hash": self.compute_manifest_hash()})

    def verify_manifest_hash(self) -> bool:
        return self.manifest_hash is not None and self.manifest_hash == self.compute_manifest_hash()
