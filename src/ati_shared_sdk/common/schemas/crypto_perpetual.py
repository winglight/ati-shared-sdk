"""Versioned contracts for the Phase 5 linear USDT perpetual boundary."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_text,
    canonical_decimal_string,
    canonical_utc_timestamp,
    parse_utc_datetime,
)


def _decimal(value: Any) -> str:
    return canonical_decimal_string(value)


def _positive(value: str, field_name: str) -> str:
    if Decimal(value) <= 0:
        raise UnifiedRuntimeContractError(f"{field_name} must be greater than zero")
    return value


def _non_negative(value: str, field_name: str) -> str:
    if Decimal(value) < 0:
        raise UnifiedRuntimeContractError(f"{field_name} must not be negative")
    return value


class PerpetualExecutionPolicyV1(UnifiedRuntimeModel):
    """Admin-owned execution semantics; no exchange-native params are accepted."""

    schema_version: Literal["perpetual-execution-policy.v1"] = Field(alias="schemaVersion")
    execution_policy_id: str = Field(alias="executionPolicyId")
    execution_target_id: str = Field(alias="executionTargetId")
    market_data_target_id: str = Field(alias="marketDataTargetId")
    risk_domain_id: Literal["crypto_perpetual_24x7"] = Field(alias="riskDomainId")
    position_mode: Literal["ONE_WAY"] = Field(alias="positionMode")
    margin_mode: Literal["ISOLATED"] = Field(alias="marginMode")
    leverage_decimal: str = Field(alias="leverageDecimal")
    settlement_currency: Literal["USDT", "USDC"] = Field(alias="settlementCurrency")
    allowed_instrument_ids: list[str] = Field(alias="allowedInstrumentIds", min_length=1)
    order_types: list[Literal["MARKET", "LIMIT"]] = Field(alias="orderTypes", min_length=1)
    time_in_force: list[Literal["GTC", "IOC"]] = Field(alias="timeInForce", min_length=1)
    mark_freshness_seconds: int = Field(default=5, alias="markFreshnessSeconds", gt=0)
    index_freshness_seconds: int = Field(default=10, alias="indexFreshnessSeconds", gt=0)
    funding_freshness_seconds: int = Field(default=60, alias="fundingFreshnessSeconds", gt=0)
    liquidation_distance_block_decimal: str = Field(
        default="0.2",
        alias="liquidationDistanceBlockDecimal",
    )
    live: bool = False

    @field_validator(
        "execution_policy_id",
        "execution_target_id",
        "market_data_target_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("allowed_instrument_ids")
    @classmethod
    def _validate_instruments(cls, value: list[str]) -> list[str]:
        normalized = [_require_identifier(item, "allowedInstrumentIds") for item in value]
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("allowedInstrumentIds must be unique")
        if any(not item.startswith("crypto-perpetual:") for item in normalized):
            raise UnifiedRuntimeContractError(
                "allowedInstrumentIds must use crypto-perpetual identities"
            )
        return normalized

    @field_validator("order_types", "time_in_force")
    @classmethod
    def _validate_unique_capabilities(cls, value: list[str], info: Any) -> list[str]:
        if len(set(value)) != len(value):
            raise UnifiedRuntimeContractError(f"{info.field_name} must be unique")
        return value

    @field_validator(
        "leverage_decimal",
        "liquidation_distance_block_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _decimal(value)

    @model_validator(mode="after")
    def _validate_policy(self) -> "PerpetualExecutionPolicyV1":
        if not Decimal("1") <= Decimal(self.leverage_decimal) <= Decimal("125"):
            raise UnifiedRuntimeContractError("Perpetual leverage must be between 1x and 125x")
        if not self.live and self.leverage_decimal != "2":
            raise UnifiedRuntimeContractError("The existing Demo policy uses fixed 2x leverage")
        block = Decimal(self.liquidation_distance_block_decimal)
        if block <= 0 or block >= 1:
            raise UnifiedRuntimeContractError(
                "liquidationDistanceBlockDecimal must be between zero and one"
            )
        if self.mark_freshness_seconds != 5:
            raise UnifiedRuntimeContractError("Phase 5 mark freshness must be 5 seconds")
        if self.index_freshness_seconds != 10:
            raise UnifiedRuntimeContractError("Phase 5 index freshness must be 10 seconds")
        if self.funding_freshness_seconds != 60:
            raise UnifiedRuntimeContractError("Phase 5 funding freshness must be 60 seconds")
        return self


class PerpetualPositionRiskV1(UnifiedRuntimeModel):
    """Target-scoped risk snapshot for one signed one-way linear position."""

    schema_version: Literal["perpetual-position-risk.v1"] = Field(alias="schemaVersion")
    account_id: str = Field(alias="accountId")
    execution_target_id: str = Field(alias="executionTargetId")
    instrument_id: str = Field(alias="instrumentId")
    position_group_id: str | None = Field(default=None, alias="positionGroupId")
    signed_contracts_decimal: str = Field(alias="signedContractsDecimal")
    contract_multiplier_decimal: str = Field(alias="contractMultiplierDecimal")
    base_exposure_decimal: str = Field(alias="baseExposureDecimal")
    mark_notional_decimal: str = Field(alias="markNotionalDecimal")
    average_entry_price_decimal: str | None = Field(default=None, alias="averageEntryPriceDecimal")
    mark_price_decimal: str = Field(alias="markPriceDecimal")
    index_price_decimal: str = Field(alias="indexPriceDecimal")
    leverage_decimal: str = Field(alias="leverageDecimal")
    margin_mode: Literal["ISOLATED"] = Field(alias="marginMode")
    position_mode: Literal["ONE_WAY"] = Field(alias="positionMode")
    initial_margin_decimal: str = Field(alias="initialMarginDecimal")
    maintenance_margin_decimal: str = Field(alias="maintenanceMarginDecimal")
    margin_ratio_decimal: str = Field(alias="marginRatioDecimal")
    liquidation_price_decimal: str | None = Field(default=None, alias="liquidationPriceDecimal")
    liquidation_distance_decimal: str | None = Field(
        default=None,
        alias="liquidationDistanceDecimal",
    )
    unrealized_pnl_decimal: str = Field(alias="unrealizedPnlDecimal")
    settlement_currency: Literal["USDT", "USDC"] = Field(alias="settlementCurrency")
    maintenance_tier_id: str = Field(alias="maintenanceTierId")
    metadata_version: int = Field(alias="metadataVersion", ge=1)
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")
    reconciled_at: str = Field(alias="reconciledAt")

    @field_validator(
        "account_id",
        "execution_target_id",
        "instrument_id",
        "position_group_id",
        "maintenance_tier_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "signed_contracts_decimal",
        "contract_multiplier_decimal",
        "base_exposure_decimal",
        "mark_notional_decimal",
        "average_entry_price_decimal",
        "mark_price_decimal",
        "index_price_decimal",
        "leverage_decimal",
        "initial_margin_decimal",
        "maintenance_margin_decimal",
        "margin_ratio_decimal",
        "liquidation_price_decimal",
        "liquidation_distance_decimal",
        "unrealized_pnl_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else _decimal(value)

    @field_validator(
        "contract_multiplier_decimal",
        "mark_price_decimal",
        "index_price_decimal",
        "leverage_decimal",
        "average_entry_price_decimal",
        "liquidation_price_decimal",
    )
    @classmethod
    def _validate_positive(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _positive(value, info.field_name)

    @field_validator(
        "mark_notional_decimal",
        "initial_margin_decimal",
        "maintenance_margin_decimal",
        "margin_ratio_decimal",
        "liquidation_distance_decimal",
    )
    @classmethod
    def _validate_non_negative(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _non_negative(value, info.field_name)

    @field_validator("event_time", "available_at", "reconciled_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_snapshot(self) -> "PerpetualPositionRiskV1":
        if not Decimal("1") <= Decimal(self.leverage_decimal) <= Decimal("125"):
            raise UnifiedRuntimeContractError("Perpetual position leverage must be between 1x and 125x")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if parse_utc_datetime(self.reconciled_at) < parse_utc_datetime(self.available_at):
            raise UnifiedRuntimeContractError("reconciledAt must not be earlier than availableAt")

        signed_contracts = Decimal(self.signed_contracts_decimal)
        expected_base = signed_contracts * Decimal(self.contract_multiplier_decimal)
        if Decimal(self.base_exposure_decimal) != expected_base:
            raise UnifiedRuntimeContractError(
                "baseExposureDecimal must equal signed contracts times contract multiplier"
            )
        expected_notional = abs(expected_base) * Decimal(self.mark_price_decimal)
        if Decimal(self.mark_notional_decimal) != expected_notional:
            raise UnifiedRuntimeContractError(
                "markNotionalDecimal must equal absolute base exposure times mark price"
            )
        if signed_contracts == 0:
            if self.average_entry_price_decimal is not None:
                raise UnifiedRuntimeContractError("flat positions must not declare average entry")
            if self.liquidation_price_decimal is not None:
                raise UnifiedRuntimeContractError("flat positions must not declare liquidation price")
            if self.liquidation_distance_decimal is not None:
                raise UnifiedRuntimeContractError(
                    "flat positions must not declare liquidation distance"
                )
            if Decimal(self.unrealized_pnl_decimal) != 0:
                raise UnifiedRuntimeContractError("flat positions require zero unrealized PnL")
            return self

        if self.average_entry_price_decimal is None:
            raise UnifiedRuntimeContractError("non-flat positions require averageEntryPriceDecimal")
        if self.liquidation_price_decimal is None:
            raise UnifiedRuntimeContractError("non-flat positions require liquidationPriceDecimal")
        if self.liquidation_distance_decimal is None:
            raise UnifiedRuntimeContractError(
                "non-flat positions require liquidationDistanceDecimal"
            )
        expected_upl = (
            signed_contracts
            * Decimal(self.contract_multiplier_decimal)
            * (Decimal(self.mark_price_decimal) - Decimal(self.average_entry_price_decimal))
        )
        if Decimal(self.unrealized_pnl_decimal) != expected_upl:
            raise UnifiedRuntimeContractError(
                "unrealizedPnlDecimal does not match the signed linear contract position"
            )
        expected_distance = abs(
            Decimal(self.mark_price_decimal) - Decimal(self.liquidation_price_decimal)
        ) / Decimal(self.mark_price_decimal)
        if Decimal(self.liquidation_distance_decimal) != expected_distance:
            raise UnifiedRuntimeContractError(
                "liquidationDistanceDecimal does not match mark and liquidation prices"
            )
        return self


class FundingLedgerEntryV1(UnifiedRuntimeModel):
    """Idempotent broker-actual or deterministic simulated funding entry."""

    schema_version: Literal["funding-ledger-entry.v1"] = Field(alias="schemaVersion")
    funding_entry_id: str = Field(alias="fundingEntryId")
    broker_ledger_id: str = Field(alias="brokerLedgerId")
    account_id: str = Field(alias="accountId")
    execution_target_id: str = Field(alias="executionTargetId")
    instrument_id: str = Field(alias="instrumentId")
    position_group_id: str | None = Field(default=None, alias="positionGroupId")
    signed_contracts_decimal: str | None = Field(default=None, alias="signedContractsDecimal")
    mark_notional_decimal: str | None = Field(default=None, alias="markNotionalDecimal")
    funding_rate_decimal: str | None = Field(default=None, alias="fundingRateDecimal")
    amount_decimal: str = Field(alias="amountDecimal")
    currency: Literal["USDT", "USDC"]
    source: Literal["BROKER_ACTUAL", "SIMULATION", "BACKTEST"]
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")
    reconciled_at: str = Field(alias="reconciledAt")

    @field_validator(
        "funding_entry_id",
        "broker_ledger_id",
        "account_id",
        "execution_target_id",
        "instrument_id",
        "position_group_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "signed_contracts_decimal",
        "mark_notional_decimal",
        "funding_rate_decimal",
        "amount_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return _decimal(value) if value is not None else None

    @field_validator("mark_notional_decimal")
    @classmethod
    def _validate_notional(cls, value: str | None) -> str | None:
        return _non_negative(value, "markNotionalDecimal") if value is not None else None

    @field_validator("event_time", "available_at", "reconciled_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_entry(self) -> "FundingLedgerEntryV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if parse_utc_datetime(self.reconciled_at) < parse_utc_datetime(self.available_at):
            raise UnifiedRuntimeContractError("reconciledAt must not be earlier than availableAt")
        if self.source != "BROKER_ACTUAL" and any(value is None for value in (
            self.signed_contracts_decimal, self.mark_notional_decimal, self.funding_rate_decimal
        )):
            raise UnifiedRuntimeContractError("Modeled funding requires contracts, notional and funding rate")
        if (self.signed_contracts_decimal is not None and Decimal(self.signed_contracts_decimal) == 0
                and Decimal(self.amount_decimal) != 0):
            raise UnifiedRuntimeContractError(
                "zero-contract funding entries must have zero amountDecimal"
            )
        return self


def expected_linear_funding_amount(
    *,
    signed_contracts_decimal: Any,
    mark_notional_decimal: Any,
    funding_rate_decimal: Any,
) -> str:
    """Return signed USDT funding: positive-rate longs pay and shorts receive."""

    contracts = Decimal(_decimal(signed_contracts_decimal))
    notional = Decimal(_decimal(mark_notional_decimal))
    rate = Decimal(_decimal(funding_rate_decimal))
    if notional < 0:
        raise UnifiedRuntimeContractError("markNotionalDecimal must not be negative")
    if contracts == 0 or notional == 0 or rate == 0:
        return "0"
    direction = Decimal("1") if contracts > 0 else Decimal("-1")
    return canonical_decimal_string(-(direction * notional * rate))


def require_usdt_linear_instrument(
    *,
    asset_class: str,
    perpetual_contract_kind: str | None,
    settlement_currency: str,
) -> None:
    """Small reusable fail-closed boundary for adapter and service compilers."""

    if _require_text(asset_class, "assetClass") != "CRYPTO_PERPETUAL":
        raise UnifiedRuntimeContractError("instrument assetClass must be CRYPTO_PERPETUAL")
    if perpetual_contract_kind != "LINEAR":
        raise UnifiedRuntimeContractError("perpetualContractKind must be LINEAR")
    if _require_text(settlement_currency, "settlementCurrency").upper() != "USDT":
        raise UnifiedRuntimeContractError("settlementCurrency must be USDT")
