"""Deterministic U3 portfolio snapshot and allocation-ledger reconciliation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)
from .schemas.unified_runtime_state import (
    AllocationV1,
    OrderIntentV2,
    PositionGroupV1,
    PositionV2,
)

PortfolioReconciliationStatus = Literal["RECONCILED", "DRIFT"]
PortfolioOperatingState = Literal["ACTIVE", "REDUCING", "HALTED"]
_ALLOCATION_RECONCILIATION_CODES = {
    "ALLOCATION_QUANTITY_MISMATCH",
    "UNATTRIBUTED_PHYSICAL_POSITION",
    "ALLOCATION_WITHOUT_PHYSICAL_POSITION",
    "ALLOCATION_GROUP_MISSING",
    "ALLOCATION_GROUP_MEMBERSHIP_MISSING",
}


class PortfolioPriceV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-price.v1"] = Field(alias="schemaVersion")
    instrument_id: str = Field(alias="instrumentId")
    price_decimal: str = Field(alias="priceDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    settlement_currency: str = Field(alias="settlementCurrency")
    source_id: str = Field(alias="sourceId")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("instrument_id", "source_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("price_decimal", "price_multiplier_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("settlement_currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "settlementCurrency").upper()

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_price(self) -> "PortfolioPriceV1":
        if Decimal(self.price_decimal) <= 0 or Decimal(self.price_multiplier_decimal) <= 0:
            raise UnifiedRuntimeContractError("portfolio price and multiplier must be positive")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self


class PortfolioWorkingOrderV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-working-order.v1"] = Field(alias="schemaVersion")
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    strategy_intent_id: str = Field(alias="strategyIntentId")
    deployment_id: str = Field(alias="deploymentId")
    position_group_id: str = Field(alias="positionGroupId")
    instrument_id: str = Field(alias="instrumentId")
    side: Literal["BUY", "SELL"]
    remaining_quantity_decimal: str = Field(alias="remainingQuantityDecimal")
    worst_case_price_decimal: str = Field(alias="worstCasePriceDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    margin_requirement_decimal: str = Field(default="0", alias="marginRequirementDecimal")
    reduce_only: bool = Field(alias="reduceOnly")
    status: Literal["WORKING", "PARTIAL", "CANCEL_PENDING"]
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "command_id",
        "client_order_id",
        "strategy_intent_id",
        "deployment_id",
        "position_group_id",
        "instrument_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "remaining_quantity_decimal",
        "worst_case_price_decimal",
        "price_multiplier_decimal",
        "margin_requirement_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_order(self) -> "PortfolioWorkingOrderV1":
        if any(
            Decimal(value) <= 0
            for value in (
                self.remaining_quantity_decimal,
                self.worst_case_price_decimal,
                self.price_multiplier_decimal,
            )
        ):
            raise UnifiedRuntimeContractError("working-order quantities and prices must be positive")
        if Decimal(self.margin_requirement_decimal) < 0:
            raise UnifiedRuntimeContractError("marginRequirementDecimal must not be negative")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self


class PortfolioRiskReservationV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-risk-reservation.v1"] = Field(alias="schemaVersion")
    reservation_id: str = Field(alias="reservationId")
    reservation_version: int = Field(alias="reservationVersion", ge=1)
    deployment_id: str = Field(alias="deploymentId")
    strategy_intent_id: str = Field(alias="strategyIntentId")
    position_group_id: str = Field(alias="positionGroupId")
    instrument_id: str = Field(alias="instrumentId")
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    reserved_notional_decimal: str = Field(alias="reservedNotionalDecimal")
    reserved_margin_decimal: str = Field(default="0", alias="reservedMarginDecimal")
    status: Literal["ACTIVE", "CONSUMED", "RELEASED", "EXPIRED"]
    expires_at: str = Field(alias="expiresAt")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "reservation_id",
        "deployment_id",
        "strategy_intent_id",
        "position_group_id",
        "instrument_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "reserved_notional_decimal",
        "reserved_margin_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("expires_at", "event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_reservation(self) -> "PortfolioRiskReservationV1":
        if Decimal(self.quantity_decimal) <= 0 or Decimal(self.reserved_notional_decimal) <= 0:
            raise UnifiedRuntimeContractError("reservation quantity and notional must be positive")
        if Decimal(self.reserved_margin_decimal) < 0:
            raise UnifiedRuntimeContractError("reservedMarginDecimal must not be negative")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if parse_utc_datetime(self.expires_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("expiresAt must not be earlier than eventTime")
        return self


class PortfolioReconciliationIssueV1(UnifiedRuntimeModel):
    code: Literal[
        "ALLOCATION_QUANTITY_MISMATCH",
        "UNATTRIBUTED_PHYSICAL_POSITION",
        "ALLOCATION_WITHOUT_PHYSICAL_POSITION",
        "ALLOCATION_GROUP_MISSING",
        "ALLOCATION_GROUP_MEMBERSHIP_MISSING",
        "MISSING_PRICE",
        "STALE_PRICE",
        "UNSUPPORTED_SETTLEMENT_CURRENCY",
    ]
    component_id: str = Field(alias="componentId")
    instrument_id: str | None = Field(default=None, alias="instrumentId")
    expected_decimal: str | None = Field(default=None, alias="expectedDecimal")
    actual_decimal: str | None = Field(default=None, alias="actualDecimal")
    detail: str

    @field_validator("component_id", "instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator("expected_decimal", "actual_decimal", mode="before")
    @classmethod
    def _normalize_optional_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @field_validator("detail")
    @classmethod
    def _validate_detail(cls, value: str) -> str:
        return _require_text(value, "detail")


class PortfolioExposureV1(UnifiedRuntimeModel):
    base_currency: str = Field(alias="baseCurrency")
    long_exposure_decimal: str = Field(alias="longExposureDecimal")
    short_exposure_decimal: str = Field(alias="shortExposureDecimal")
    gross_exposure_decimal: str = Field(alias="grossExposureDecimal")
    net_exposure_decimal: str = Field(alias="netExposureDecimal")
    working_order_gross_decimal: str = Field(alias="workingOrderGrossDecimal")
    active_reservation_gross_decimal: str = Field(alias="activeReservationGrossDecimal")
    by_instrument_decimal: dict[str, str] = Field(alias="byInstrumentDecimal")

    @field_validator("base_currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "baseCurrency").upper()

    @field_validator(
        "long_exposure_decimal",
        "short_exposure_decimal",
        "gross_exposure_decimal",
        "net_exposure_decimal",
        "working_order_gross_decimal",
        "active_reservation_gross_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("by_instrument_decimal", mode="before")
    @classmethod
    def _normalize_instrument_exposure(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {
            _require_identifier(key, "byInstrumentDecimal key"): canonical_decimal_string(item)
            for key, item in sorted(value.items())
        }

    @model_validator(mode="after")
    def _validate_totals(self) -> "PortfolioExposureV1":
        long_value = Decimal(self.long_exposure_decimal)
        short_value = Decimal(self.short_exposure_decimal)
        if long_value < 0 or short_value > 0:
            raise UnifiedRuntimeContractError("long exposure must be non-negative and short exposure non-positive")
        expected_long = sum(
            (
                Decimal(value)
                for value in self.by_instrument_decimal.values()
                if Decimal(value) > 0
            ),
            Decimal("0"),
        )
        expected_short = sum(
            (
                Decimal(value)
                for value in self.by_instrument_decimal.values()
                if Decimal(value) < 0
            ),
            Decimal("0"),
        )
        if long_value != expected_long or short_value != expected_short:
            raise UnifiedRuntimeContractError(
                "long/short exposure does not reconcile byInstrumentDecimal"
            )
        if Decimal(self.gross_exposure_decimal) != long_value + abs(short_value):
            raise UnifiedRuntimeContractError("grossExposureDecimal does not reconcile")
        if Decimal(self.net_exposure_decimal) != long_value + short_value:
            raise UnifiedRuntimeContractError("netExposureDecimal does not reconcile")
        return self


class PortfolioStateSnapshotV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-state-snapshot.v1"] = Field(alias="schemaVersion")
    snapshot_id: str = Field(alias="snapshotId")
    state_version: int = Field(alias="stateVersion", ge=1)
    account_id: str = Field(alias="accountId")
    base_currency: str = Field(alias="baseCurrency")
    operating_state: PortfolioOperatingState = Field(default="ACTIVE", alias="operatingState")
    cash_decimal: str = Field(alias="cashDecimal")
    equity_decimal: str = Field(alias="equityDecimal")
    buying_power_decimal: str = Field(alias="buyingPowerDecimal")
    margin_used_decimal: str = Field(alias="marginUsedDecimal")
    physical_positions: list[PositionV2] = Field(default_factory=list, alias="physicalPositions")
    strategy_allocations: list[AllocationV1] = Field(default_factory=list, alias="strategyAllocations")
    position_groups: list[PositionGroupV1] = Field(default_factory=list, alias="positionGroups")
    working_orders: list[PortfolioWorkingOrderV1] = Field(default_factory=list, alias="workingOrders")
    pending_intents: list[OrderIntentV2] = Field(default_factory=list, alias="pendingIntents")
    risk_reservations: list[PortfolioRiskReservationV1] = Field(
        default_factory=list, alias="riskReservations"
    )
    prices: list[PortfolioPriceV1] = Field(default_factory=list)
    exposure: PortfolioExposureV1
    reconciliation_status: PortfolioReconciliationStatus = Field(alias="reconciliationStatus")
    reconciliation_issues: list[PortfolioReconciliationIssueV1] = Field(
        default_factory=list, alias="reconciliationIssues"
    )
    stale_components: list[str] = Field(default_factory=list, alias="staleComponents")
    covariance_model_version: str | None = Field(default=None, alias="covarianceModelVersion")
    factor_model_version: str | None = Field(default=None, alias="factorModelVersion")
    classification_model_version: str | None = Field(
        default=None, alias="classificationModelVersion"
    )
    liquidity_model_version: str | None = Field(default=None, alias="liquidityModelVersion")
    policy_versions: dict[str, str] = Field(default_factory=dict, alias="policyVersions")
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    snapshot_hash: str | None = Field(default=None, alias="snapshotHash")

    @field_validator("snapshot_id", "account_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("base_currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "baseCurrency").upper()

    @field_validator(
        "cash_decimal",
        "equity_decimal",
        "buying_power_decimal",
        "margin_used_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("stale_components")
    @classmethod
    def _validate_stale_components(cls, value: list[str]) -> list[str]:
        normalized = [_require_identifier(item, "staleComponents") for item in value]
        if len(normalized) != len(set(normalized)):
            raise UnifiedRuntimeContractError("staleComponents must be unique")
        return sorted(normalized)

    @field_validator("policy_versions")
    @classmethod
    def _validate_policy_versions(cls, value: dict[str, str]) -> dict[str, str]:
        return {
            _require_identifier(key, "policyVersions key"): _require_text(item, "policy version")
            for key, item in sorted(value.items())
        }

    @field_validator(
        "covariance_model_version",
        "factor_model_version",
        "classification_model_version",
        "liquidity_model_version",
    )
    @classmethod
    def _validate_model_versions(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator("as_of", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("snapshot_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "snapshotHash")

    @model_validator(mode="after")
    def _validate_snapshot(self) -> "PortfolioStateSnapshotV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than asOf")
        for field_name in ("equity_decimal", "buying_power_decimal", "margin_used_decimal"):
            if Decimal(getattr(self, field_name)) < 0:
                raise UnifiedRuntimeContractError(f"{field_name} must not be negative")
        unique_sets = (
            ("positionId", [item.position_id for item in self.physical_positions]),
            ("allocationId", [item.allocation_id for item in self.strategy_allocations]),
            ("positionGroupId", [item.position_group_id for item in self.position_groups]),
            ("commandId", [item.command_id for item in self.working_orders]),
            ("pending commandId", [item.command_id for item in self.pending_intents]),
            ("reservationId", [item.reservation_id for item in self.risk_reservations]),
            ("price instrumentId", [item.instrument_id for item in self.prices]),
        )
        for label, values in unique_sets:
            if len(values) != len(set(values)):
                raise UnifiedRuntimeContractError(f"portfolio snapshot {label} values must be unique")
        has_allocation_drift = any(
            item.code in _ALLOCATION_RECONCILIATION_CODES
            for item in self.reconciliation_issues
        )
        if (self.reconciliation_status == "DRIFT") != has_allocation_drift:
            raise UnifiedRuntimeContractError(
                "reconciliationStatus must reflect physical/allocation ledger drift"
            )
        if self.snapshot_hash is not None and self.snapshot_hash != self.compute_snapshot_hash():
            raise UnifiedRuntimeContractError("snapshotHash does not match canonical portfolio snapshot")
        return self

    def compute_snapshot_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"snapshotHash"})

    def with_computed_hash(self) -> "PortfolioStateSnapshotV1":
        return self.model_copy(update={"snapshot_hash": self.compute_snapshot_hash()})

    def verify_snapshot_hash(self) -> bool:
        return self.snapshot_hash is not None and self.snapshot_hash == self.compute_snapshot_hash()


def build_portfolio_state_snapshot(
    *,
    snapshot_id: str,
    state_version: int,
    account_id: str,
    base_currency: str,
    cash: Any,
    equity: Any,
    buying_power: Any,
    margin_used: Any,
    physical_positions: Sequence[PositionV2 | Mapping[str, Any]],
    strategy_allocations: Sequence[AllocationV1 | Mapping[str, Any]],
    position_groups: Sequence[PositionGroupV1 | Mapping[str, Any]],
    working_orders: Sequence[PortfolioWorkingOrderV1 | Mapping[str, Any]] = (),
    pending_intents: Sequence[OrderIntentV2 | Mapping[str, Any]] = (),
    risk_reservations: Sequence[PortfolioRiskReservationV1 | Mapping[str, Any]] = (),
    prices: Sequence[PortfolioPriceV1 | Mapping[str, Any]] = (),
    price_freshness_seconds: Mapping[str, int] | None = None,
    operating_state: PortfolioOperatingState = "ACTIVE",
    covariance_model_version: str | None = None,
    factor_model_version: str | None = None,
    classification_model_version: str | None = None,
    liquidity_model_version: str | None = None,
    policy_versions: Mapping[str, str] | None = None,
    as_of: Any,
    available_at: Any,
) -> PortfolioStateSnapshotV1:
    positions = [
        item if isinstance(item, PositionV2) else PositionV2.model_validate(item)
        for item in physical_positions
    ]
    allocations = [
        item if isinstance(item, AllocationV1) else AllocationV1.model_validate(item)
        for item in strategy_allocations
    ]
    groups = [
        item if isinstance(item, PositionGroupV1) else PositionGroupV1.model_validate(item)
        for item in position_groups
    ]
    working = [
        item if isinstance(item, PortfolioWorkingOrderV1) else PortfolioWorkingOrderV1.model_validate(item)
        for item in working_orders
    ]
    pending = [
        item if isinstance(item, OrderIntentV2) else OrderIntentV2.model_validate(item)
        for item in pending_intents
    ]
    reservations = [
        item
        if isinstance(item, PortfolioRiskReservationV1)
        else PortfolioRiskReservationV1.model_validate(item)
        for item in risk_reservations
    ]
    price_rows = [
        item if isinstance(item, PortfolioPriceV1) else PortfolioPriceV1.model_validate(item)
        for item in prices
    ]
    positions.sort(key=lambda item: item.position_id)
    allocations.sort(key=lambda item: item.allocation_id)
    groups.sort(key=lambda item: item.position_group_id)
    working.sort(key=lambda item: (item.command_id, item.client_order_id))
    pending.sort(key=lambda item: (item.command_id, item.client_order_id))
    reservations.sort(key=lambda item: item.reservation_id)
    price_rows.sort(key=lambda item: item.instrument_id)
    normalized_as_of = canonical_utc_timestamp(as_of)
    normalized_base = _require_text(base_currency, "baseCurrency").upper()
    price_by_instrument = {item.instrument_id: item for item in price_rows}
    position_by_instrument: dict[str, Decimal] = {}
    for position in positions:
        position_by_instrument[position.instrument_id] = (
            position_by_instrument.get(position.instrument_id, Decimal("0"))
            + Decimal(position.quantity_decimal)
        )
    allocation_by_instrument: dict[str, Decimal] = {}
    for allocation in allocations:
        allocation_by_instrument[allocation.instrument_id] = (
            allocation_by_instrument.get(allocation.instrument_id, Decimal("0"))
            + Decimal(allocation.quantity_decimal)
        )

    issues: list[PortfolioReconciliationIssueV1] = []
    all_instruments = sorted(set(position_by_instrument) | set(allocation_by_instrument))
    for instrument_id in all_instruments:
        physical = position_by_instrument.get(instrument_id, Decimal("0"))
        virtual = allocation_by_instrument.get(instrument_id, Decimal("0"))
        if physical == virtual:
            continue
        if physical != 0 and virtual == 0:
            code = "UNATTRIBUTED_PHYSICAL_POSITION"
        elif physical == 0 and virtual != 0:
            code = "ALLOCATION_WITHOUT_PHYSICAL_POSITION"
        else:
            code = "ALLOCATION_QUANTITY_MISMATCH"
        issues.append(
            PortfolioReconciliationIssueV1(
                code=code,
                componentId=f"allocation-ledger:{instrument_id}",
                instrumentId=instrument_id,
                expectedDecimal=physical,
                actualDecimal=virtual,
                detail="physical position quantity does not equal summed strategy allocations",
            )
        )

    group_by_id = {item.position_group_id: item for item in groups}
    for allocation in allocations:
        group = group_by_id.get(allocation.position_group_id)
        if group is None:
            issues.append(
                PortfolioReconciliationIssueV1(
                    code="ALLOCATION_GROUP_MISSING",
                    componentId=allocation.allocation_id,
                    instrumentId=allocation.instrument_id,
                    detail="allocation references an absent PositionGroupV1",
                )
            )
        elif group.allocation_ids and allocation.allocation_id not in group.allocation_ids:
            issues.append(
                PortfolioReconciliationIssueV1(
                    code="ALLOCATION_GROUP_MEMBERSHIP_MISSING",
                    componentId=allocation.allocation_id,
                    instrumentId=allocation.instrument_id,
                    detail="allocation is absent from PositionGroupV1 allocationIds",
                )
            )

    stale_components: list[str] = []
    exposure_by_instrument: dict[str, Decimal] = {}
    as_of_dt = parse_utc_datetime(normalized_as_of)
    freshness = dict(price_freshness_seconds or {})
    for instrument_id, quantity in sorted(position_by_instrument.items()):
        if quantity == 0:
            exposure_by_instrument[instrument_id] = Decimal("0")
            continue
        price = price_by_instrument.get(instrument_id)
        if price is None:
            component = f"price:{instrument_id}"
            stale_components.append(component)
            issues.append(
                PortfolioReconciliationIssueV1(
                    code="MISSING_PRICE",
                    componentId=component,
                    instrumentId=instrument_id,
                    detail="non-zero physical position requires an explicit portfolio price",
                )
            )
            continue
        if price.settlement_currency != normalized_base:
            issues.append(
                PortfolioReconciliationIssueV1(
                    code="UNSUPPORTED_SETTLEMENT_CURRENCY",
                    componentId=f"currency:{instrument_id}",
                    instrumentId=instrument_id,
                    detail="U3A requires explicit base-currency prices; FX inference is forbidden",
                )
            )
            continue
        age_seconds = (as_of_dt - parse_utc_datetime(price.available_at)).total_seconds()
        limit = freshness.get(instrument_id)
        if age_seconds < 0 or limit is None or age_seconds > limit:
            component = f"price:{instrument_id}"
            stale_components.append(component)
            issues.append(
                PortfolioReconciliationIssueV1(
                    code="STALE_PRICE",
                    componentId=component,
                    instrumentId=instrument_id,
                    detail="price freshness is absent or exceeded at snapshot asOf",
                )
            )
        exposure_by_instrument[instrument_id] = (
            quantity * Decimal(price.price_decimal) * Decimal(price.price_multiplier_decimal)
        )

    long_exposure = sum(
        (value for value in exposure_by_instrument.values() if value > 0),
        Decimal("0"),
    )
    short_exposure = sum(
        (value for value in exposure_by_instrument.values() if value < 0),
        Decimal("0"),
    )
    working_gross = sum(
        Decimal(item.remaining_quantity_decimal)
        * Decimal(item.worst_case_price_decimal)
        * Decimal(item.price_multiplier_decimal)
        for item in working
    )
    active_reservation_gross = sum(
        Decimal(item.reserved_notional_decimal)
        for item in reservations
        if item.status == "ACTIVE" and parse_utc_datetime(item.expires_at) >= as_of_dt
    )
    exposure = PortfolioExposureV1(
        baseCurrency=normalized_base,
        longExposureDecimal=long_exposure,
        shortExposureDecimal=short_exposure,
        grossExposureDecimal=long_exposure + abs(short_exposure),
        netExposureDecimal=long_exposure + short_exposure,
        workingOrderGrossDecimal=working_gross,
        activeReservationGrossDecimal=active_reservation_gross,
        byInstrumentDecimal=exposure_by_instrument,
    )
    sorted_issues = sorted(
        issues,
        key=lambda item: (item.code, item.component_id, str(item.instrument_id or "")),
    )
    has_allocation_drift = any(
        item.code in _ALLOCATION_RECONCILIATION_CODES for item in sorted_issues
    )
    snapshot = PortfolioStateSnapshotV1(
        schemaVersion="portfolio-state-snapshot.v1",
        snapshotId=snapshot_id,
        stateVersion=state_version,
        accountId=account_id,
        baseCurrency=normalized_base,
        operatingState=operating_state,
        cashDecimal=cash,
        equityDecimal=equity,
        buyingPowerDecimal=buying_power,
        marginUsedDecimal=margin_used,
        physicalPositions=positions,
        strategyAllocations=allocations,
        positionGroups=groups,
        workingOrders=working,
        pendingIntents=pending,
        riskReservations=reservations,
        prices=price_rows,
        exposure=exposure,
        reconciliationStatus="DRIFT" if has_allocation_drift else "RECONCILED",
        reconciliationIssues=sorted_issues,
        staleComponents=sorted(set(stale_components)),
        covarianceModelVersion=covariance_model_version,
        factorModelVersion=factor_model_version,
        classificationModelVersion=classification_model_version,
        liquidityModelVersion=liquidity_model_version,
        policyVersions=dict(policy_versions or {}),
        asOf=normalized_as_of,
        availableAt=available_at,
    )
    return snapshot.with_computed_hash()


__all__ = [
    "PortfolioExposureV1",
    "PortfolioOperatingState",
    "PortfolioPriceV1",
    "PortfolioReconciliationIssueV1",
    "PortfolioReconciliationStatus",
    "PortfolioRiskReservationV1",
    "PortfolioStateSnapshotV1",
    "PortfolioWorkingOrderV1",
    "build_portfolio_state_snapshot",
]
