"""Projected worst-case portfolio used by U3 pre-trade shadow evaluation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .portfolio_state import PortfolioStateSnapshotV1
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_decimal_string,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)


class PortfolioRequestedExposureV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-requested-exposure.v1"] = Field(alias="schemaVersion")
    request_id: str = Field(alias="requestId")
    strategy_intent_id: str = Field(alias="strategyIntentId")
    deployment_id: str = Field(alias="deploymentId")
    position_group_id: str = Field(alias="positionGroupId")
    instrument_id: str = Field(alias="instrumentId")
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    worst_case_price_decimal: str = Field(alias="worstCasePriceDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    margin_requirement_decimal: str = Field(default="0", alias="marginRequirementDecimal")
    reduce_only: bool = Field(alias="reduceOnly")

    @field_validator(
        "request_id",
        "strategy_intent_id",
        "deployment_id",
        "position_group_id",
        "instrument_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "worst_case_price_decimal",
        "price_multiplier_decimal",
        "margin_requirement_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @model_validator(mode="after")
    def _validate_request(self) -> "PortfolioRequestedExposureV1":
        if any(
            Decimal(value) <= 0
            for value in (
                self.quantity_decimal,
                self.worst_case_price_decimal,
                self.price_multiplier_decimal,
            )
        ):
            raise UnifiedRuntimeContractError("requested quantity, price and multiplier must be positive")
        if Decimal(self.margin_requirement_decimal) < 0:
            raise UnifiedRuntimeContractError("marginRequirementDecimal must not be negative")
        return self

    def signed_quantity(self) -> Decimal:
        quantity = Decimal(self.quantity_decimal)
        return quantity if self.side == "BUY" else -quantity

    def signed_notional(self) -> Decimal:
        return (
            self.signed_quantity()
            * Decimal(self.worst_case_price_decimal)
            * Decimal(self.price_multiplier_decimal)
        )


class ProjectedPortfolioV1(UnifiedRuntimeModel):
    schema_version: Literal["projected-portfolio.v1"] = Field(alias="schemaVersion")
    projection_id: str = Field(alias="projectionId")
    source_snapshot_id: str = Field(alias="sourceSnapshotId")
    source_snapshot_hash: str = Field(alias="sourceSnapshotHash")
    requested_exposures: list[PortfolioRequestedExposureV1] = Field(alias="requestedExposures")
    current_by_instrument_decimal: dict[str, str] = Field(alias="currentByInstrumentDecimal")
    working_order_impact_by_instrument_decimal: dict[str, str] = Field(
        alias="workingOrderImpactByInstrumentDecimal"
    )
    requested_impact_by_instrument_decimal: dict[str, str] = Field(
        alias="requestedImpactByInstrumentDecimal"
    )
    projected_by_instrument_decimal: dict[str, str] = Field(alias="projectedByInstrumentDecimal")
    committed_by_instrument_decimal: dict[str, str] = Field(alias="committedByInstrumentDecimal")
    projected_long_decimal: str = Field(alias="projectedLongDecimal")
    projected_short_decimal: str = Field(alias="projectedShortDecimal")
    projected_gross_decimal: str = Field(alias="projectedGrossDecimal")
    projected_net_decimal: str = Field(alias="projectedNetDecimal")
    active_reservation_gross_decimal: str = Field(alias="activeReservationGrossDecimal")
    committed_gross_decimal: str = Field(alias="committedGrossDecimal")
    projected_margin_used_decimal: str = Field(alias="projectedMarginUsedDecimal")
    projection_hash: str | None = Field(default=None, alias="projectionHash")

    @field_validator("projection_id", "source_snapshot_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("source_snapshot_hash", "projection_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator(
        "projected_long_decimal",
        "projected_short_decimal",
        "projected_gross_decimal",
        "projected_net_decimal",
        "active_reservation_gross_decimal",
        "committed_gross_decimal",
        "projected_margin_used_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator(
        "current_by_instrument_decimal",
        "working_order_impact_by_instrument_decimal",
        "requested_impact_by_instrument_decimal",
        "projected_by_instrument_decimal",
        "committed_by_instrument_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_maps(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {
            _require_identifier(key, "instrument exposure key"): canonical_decimal_string(item)
            for key, item in sorted(value.items())
        }

    @model_validator(mode="after")
    def _validate_projection(self) -> "ProjectedPortfolioV1":
        long_value = Decimal(self.projected_long_decimal)
        short_value = Decimal(self.projected_short_decimal)
        if long_value < 0 or short_value > 0:
            raise UnifiedRuntimeContractError("projected long/short exposure signs are invalid")
        expected_long = sum(
            (
                Decimal(value)
                for value in self.projected_by_instrument_decimal.values()
                if Decimal(value) > 0
            ),
            Decimal("0"),
        )
        expected_short = sum(
            (
                Decimal(value)
                for value in self.projected_by_instrument_decimal.values()
                if Decimal(value) < 0
            ),
            Decimal("0"),
        )
        if long_value != expected_long or short_value != expected_short:
            raise UnifiedRuntimeContractError(
                "projected long/short exposure does not reconcile by instrument"
            )
        if Decimal(self.projected_gross_decimal) != long_value + abs(short_value):
            raise UnifiedRuntimeContractError("projectedGrossDecimal does not reconcile")
        if Decimal(self.projected_net_decimal) != long_value + short_value:
            raise UnifiedRuntimeContractError("projectedNetDecimal does not reconcile")
        committed_gross = sum(
            (abs(Decimal(value)) for value in self.committed_by_instrument_decimal.values()),
            Decimal("0"),
        )
        if Decimal(self.committed_gross_decimal) != committed_gross:
            raise UnifiedRuntimeContractError("committedGrossDecimal does not reconcile")
        if self.projection_hash is not None and self.projection_hash != self.compute_projection_hash():
            raise UnifiedRuntimeContractError("projectionHash does not match projected portfolio")
        return self

    def compute_projection_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"projectionHash"})

    def with_computed_hash(self) -> "ProjectedPortfolioV1":
        return self.model_copy(update={"projection_hash": self.compute_projection_hash()})


def project_worst_case_portfolio(
    *,
    projection_id: str,
    snapshot: PortfolioStateSnapshotV1,
    requested_exposures: Sequence[PortfolioRequestedExposureV1 | Mapping[str, Any]],
) -> ProjectedPortfolioV1:
    if not snapshot.verify_snapshot_hash():
        raise UnifiedRuntimeContractError("projected portfolio requires verified snapshotHash")
    if snapshot.reconciliation_status != "RECONCILED":
        raise UnifiedRuntimeContractError("projected portfolio rejects allocation-ledger DRIFT")
    if snapshot.stale_components:
        raise UnifiedRuntimeContractError("projected portfolio rejects stale snapshot components")
    invalid_market_data = {
        "MISSING_PRICE",
        "STALE_PRICE",
        "UNSUPPORTED_SETTLEMENT_CURRENCY",
    }
    if any(item.code in invalid_market_data for item in snapshot.reconciliation_issues):
        raise UnifiedRuntimeContractError("projected portfolio rejects invalid market-data inputs")
    requested = [
        item
        if isinstance(item, PortfolioRequestedExposureV1)
        else PortfolioRequestedExposureV1.model_validate(item)
        for item in requested_exposures
    ]
    requested.sort(key=lambda item: item.request_id)
    request_ids = [item.request_id for item in requested]
    if len(request_ids) != len(set(request_ids)):
        raise UnifiedRuntimeContractError("requested exposure requestId values must be unique")
    if snapshot.operating_state == "HALTED" and any(not item.reduce_only for item in requested):
        raise UnifiedRuntimeContractError("HALTED portfolio rejects new risk")
    if snapshot.operating_state == "REDUCING" and any(not item.reduce_only for item in requested):
        raise UnifiedRuntimeContractError("REDUCING portfolio only permits reduce-only requests")

    current = {
        key: Decimal(value)
        for key, value in snapshot.exposure.by_instrument_decimal.items()
    }
    physical_quantity: dict[str, Decimal] = {}
    for position in snapshot.physical_positions:
        physical_quantity[position.instrument_id] = (
            physical_quantity.get(position.instrument_id, Decimal("0"))
            + Decimal(position.quantity_decimal)
        )
    working_impact: dict[str, Decimal] = {}
    working_buy: dict[str, Decimal] = {}
    working_sell: dict[str, Decimal] = {}
    working_margin = Decimal("0")
    reduce_committed_quantity: dict[str, Decimal] = {}
    for order in snapshot.working_orders:
        signed_quantity = Decimal(order.remaining_quantity_decimal)
        if order.side == "SELL":
            signed_quantity = -signed_quantity
        reducible_quantity = physical_quantity.get(
            order.instrument_id, Decimal("0")
        ) + reduce_committed_quantity.get(
            order.instrument_id, Decimal("0")
        )
        if order.reduce_only and (
            reducible_quantity == 0
            or reducible_quantity * signed_quantity >= 0
            or abs(signed_quantity) > abs(reducible_quantity)
        ):
            raise UnifiedRuntimeContractError(
                "reduce-only working order must reduce without reversing physical exposure"
            )
        if order.reduce_only:
            reduce_committed_quantity[order.instrument_id] = (
                reduce_committed_quantity.get(order.instrument_id, Decimal("0"))
                + signed_quantity
            )
            # A reduce-only fill is not guaranteed. Worst-case exposure therefore
            # receives no risk relief until the physical fill is reconciled.
            continue
        signed_notional = (
            signed_quantity
            * Decimal(order.worst_case_price_decimal)
            * Decimal(order.price_multiplier_decimal)
        )
        working_impact[order.instrument_id] = working_impact.get(
            order.instrument_id, Decimal("0")
        ) + signed_notional
        side_impacts = working_buy if signed_notional > 0 else working_sell
        side_impacts[order.instrument_id] = side_impacts.get(
            order.instrument_id, Decimal("0")
        ) + signed_notional
        working_margin += Decimal(order.margin_requirement_decimal)

    requested_impact: dict[str, Decimal] = {}
    requested_buy: dict[str, Decimal] = {}
    requested_sell: dict[str, Decimal] = {}
    for item in requested:
        reducible_quantity = (
            physical_quantity.get(item.instrument_id, Decimal("0"))
            + reduce_committed_quantity.get(item.instrument_id, Decimal("0"))
        )
        signed_quantity = item.signed_quantity()
        if item.reduce_only and (
            reducible_quantity == 0
            or reducible_quantity * signed_quantity >= 0
            or abs(signed_quantity) > abs(reducible_quantity)
        ):
            raise UnifiedRuntimeContractError(
                "reduce-only request must reduce without reversing physical exposure"
            )
        if item.reduce_only:
            reduce_committed_quantity[item.instrument_id] = (
                reduce_committed_quantity.get(item.instrument_id, Decimal("0"))
                + signed_quantity
            )
            # Do not count an unfilled exit as already-reduced exposure.
            continue
        requested_impact[item.instrument_id] = requested_impact.get(
            item.instrument_id, Decimal("0")
        ) + item.signed_notional()
        side_impacts = requested_buy if item.side == "BUY" else requested_sell
        side_impacts[item.instrument_id] = side_impacts.get(
            item.instrument_id, Decimal("0")
        ) + item.signed_notional()

    reservation_buy: dict[str, Decimal] = {}
    reservation_sell: dict[str, Decimal] = {}
    reservation_margin = Decimal("0")
    for reservation in snapshot.risk_reservations:
        if reservation.status != "ACTIVE" or parse_utc_datetime(
            reservation.expires_at
        ) < parse_utc_datetime(snapshot.as_of):
            continue
        notional = Decimal(reservation.reserved_notional_decimal)
        side_impacts = reservation_buy if reservation.side == "BUY" else reservation_sell
        signed_notional = notional if reservation.side == "BUY" else -notional
        side_impacts[reservation.instrument_id] = side_impacts.get(
            reservation.instrument_id, Decimal("0")
        ) + signed_notional
        reservation_margin += Decimal(reservation.reserved_margin_decimal)

    instruments = sorted(
        set(current)
        | set(working_impact)
        | set(requested_impact)
        | set(reservation_buy)
        | set(reservation_sell)
    )

    def worst_case_signed(
        base: Decimal,
        buy_impact: Decimal,
        sell_impact: Decimal,
    ) -> Decimal:
        candidates = (
            base,
            base + buy_impact,
            base + sell_impact,
            base + buy_impact + sell_impact,
        )
        return max(candidates, key=lambda value: (abs(value), value))

    projected: dict[str, Decimal] = {}
    committed: dict[str, Decimal] = {}
    for instrument_id in instruments:
        base = current.get(instrument_id, Decimal("0"))
        buy_impact = working_buy.get(instrument_id, Decimal("0")) + requested_buy.get(
            instrument_id, Decimal("0")
        )
        sell_impact = working_sell.get(instrument_id, Decimal("0")) + requested_sell.get(
            instrument_id, Decimal("0")
        )
        projected[instrument_id] = worst_case_signed(base, buy_impact, sell_impact)
        committed[instrument_id] = worst_case_signed(
            base,
            buy_impact + reservation_buy.get(instrument_id, Decimal("0")),
            sell_impact + reservation_sell.get(instrument_id, Decimal("0")),
        )
    long_value = sum((value for value in projected.values() if value > 0), Decimal("0"))
    short_value = sum((value for value in projected.values() if value < 0), Decimal("0"))
    gross_value = long_value + abs(short_value)
    reservation_gross = Decimal(snapshot.exposure.active_reservation_gross_decimal)
    committed_gross = sum((abs(value) for value in committed.values()), Decimal("0"))
    requested_margin = sum(
        Decimal(item.margin_requirement_decimal) for item in requested if not item.reduce_only
    )
    result = ProjectedPortfolioV1(
        schemaVersion="projected-portfolio.v1",
        projectionId=projection_id,
        sourceSnapshotId=snapshot.snapshot_id,
        sourceSnapshotHash=snapshot.snapshot_hash,
        requestedExposures=requested,
        currentByInstrumentDecimal=current,
        workingOrderImpactByInstrumentDecimal=working_impact,
        requestedImpactByInstrumentDecimal=requested_impact,
        projectedByInstrumentDecimal=projected,
        committedByInstrumentDecimal=committed,
        projectedLongDecimal=long_value,
        projectedShortDecimal=short_value,
        projectedGrossDecimal=gross_value,
        projectedNetDecimal=long_value + short_value,
        activeReservationGrossDecimal=reservation_gross,
        committedGrossDecimal=committed_gross,
        projectedMarginUsedDecimal=(
            Decimal(snapshot.margin_used_decimal)
            + working_margin
            + reservation_margin
            + requested_margin
        ),
    )
    return result.with_computed_hash()


__all__ = [
    "PortfolioRequestedExposureV1",
    "ProjectedPortfolioV1",
    "project_worst_case_portfolio",
]
