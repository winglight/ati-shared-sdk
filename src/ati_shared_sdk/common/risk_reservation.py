"""Deterministic CAS/TTL ledger for U3 portfolio risk reservations."""

from __future__ import annotations

from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .portfolio_state import PortfolioRiskReservationV1
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)

RiskReservationEventType = Literal["CREATE", "CONSUME", "RELEASE", "EXPIRE"]


class RiskReservationEventV1(UnifiedRuntimeModel):
    schema_version: Literal["risk-reservation-event.v1"] = Field(alias="schemaVersion")
    event_id: str = Field(alias="eventId")
    event_type: RiskReservationEventType = Field(alias="eventType")
    expected_ledger_version: int = Field(alias="expectedLedgerVersion", ge=0)
    reservation_id: str | None = Field(default=None, alias="reservationId")
    reservation: PortfolioRiskReservationV1 | None = None
    reason: str | None = None
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("event_id", "reservation_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_event(self) -> "RiskReservationEventV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if self.event_type == "CREATE":
            if self.reservation is None:
                raise UnifiedRuntimeContractError("CREATE requires reservation")
            if self.reservation_id not in {None, self.reservation.reservation_id}:
                raise UnifiedRuntimeContractError(
                    "CREATE reservationId must match reservation payload"
                )
            if self.reservation.status != "ACTIVE":
                raise UnifiedRuntimeContractError("CREATE reservation must be ACTIVE")
        elif self.reservation_id is None or self.reservation is not None:
            raise UnifiedRuntimeContractError(
                f"{self.event_type} requires reservationId and forbids reservation payload"
            )
        return self


class RiskReservationLedgerV1(UnifiedRuntimeModel):
    schema_version: Literal["risk-reservation-ledger.v1"] = Field(alias="schemaVersion")
    ledger_id: str = Field(alias="ledgerId")
    account_id: str = Field(alias="accountId")
    ledger_version: int = Field(default=0, alias="ledgerVersion", ge=0)
    reservations: list[PortfolioRiskReservationV1] = Field(default_factory=list)
    processed_event_hashes: dict[str, str] = Field(
        default_factory=dict, alias="processedEventHashes"
    )
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    ledger_hash: str | None = Field(default=None, alias="ledgerHash")

    @field_validator("ledger_id", "account_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("processed_event_hashes")
    @classmethod
    def _validate_event_hashes(cls, value: dict[str, str]) -> dict[str, str]:
        return {
            _require_identifier(key, "processedEventHashes key"): _require_sha256(
                item, "processedEventHashes value"
            )
            for key, item in sorted(value.items())
        }

    @field_validator("as_of", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("ledger_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "ledgerHash")

    @model_validator(mode="after")
    def _validate_ledger(self) -> "RiskReservationLedgerV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than asOf")
        identities = [item.reservation_id for item in self.reservations]
        if len(identities) != len(set(identities)):
            raise UnifiedRuntimeContractError("reservationId values must be unique")
        if self.ledger_hash is not None and self.ledger_hash != self.compute_ledger_hash():
            raise UnifiedRuntimeContractError("ledgerHash does not match reservation ledger")
        return self

    def compute_ledger_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"ledgerHash"})

    def with_computed_hash(self) -> "RiskReservationLedgerV1":
        return self.model_copy(update={"ledger_hash": self.compute_ledger_hash()})

    def verify_ledger_hash(self) -> bool:
        return self.ledger_hash is not None and self.ledger_hash == self.compute_ledger_hash()


def create_risk_reservation_ledger(
    *,
    ledger_id: str,
    account_id: str,
    as_of: Any,
    available_at: Any | None = None,
) -> RiskReservationLedgerV1:
    normalized_as_of = canonical_utc_timestamp(as_of)
    return RiskReservationLedgerV1(
        schemaVersion="risk-reservation-ledger.v1",
        ledgerId=ledger_id,
        accountId=account_id,
        asOf=normalized_as_of,
        availableAt=available_at if available_at is not None else normalized_as_of,
    ).with_computed_hash()


def apply_risk_reservation_event(
    ledger: RiskReservationLedgerV1,
    event: RiskReservationEventV1 | Mapping[str, Any],
) -> RiskReservationLedgerV1:
    parsed = (
        event
        if isinstance(event, RiskReservationEventV1)
        else RiskReservationEventV1.model_validate(event)
    )
    event_hash = compute_runtime_contract_hash(parsed)
    existing_hash = ledger.processed_event_hashes.get(parsed.event_id)
    if existing_hash is not None:
        if existing_hash != event_hash:
            raise UnifiedRuntimeContractError(
                "risk reservation eventId was replayed with different content"
            )
        return ledger
    if parsed.expected_ledger_version != ledger.ledger_version:
        raise UnifiedRuntimeContractError(
            f"risk reservation CAS conflict: expected ledgerVersion "
            f"{parsed.expected_ledger_version}, actual {ledger.ledger_version}"
        )
    if parse_utc_datetime(parsed.available_at) < parse_utc_datetime(ledger.available_at):
        raise UnifiedRuntimeContractError(
            "risk reservation events must be applied in availableAt order"
        )
    next_ledger = ledger.model_copy(deep=True)
    by_id = {item.reservation_id: item for item in next_ledger.reservations}
    if parsed.event_type == "CREATE":
        assert parsed.reservation is not None
        reservation = parsed.reservation
        if reservation.reservation_id in by_id:
            raise UnifiedRuntimeContractError("reservationId already exists")
        if parse_utc_datetime(reservation.expires_at) <= parse_utc_datetime(parsed.event_time):
            raise UnifiedRuntimeContractError("cannot create an already-expired reservation")
        next_ledger.reservations.append(reservation)
    else:
        reservation = by_id.get(str(parsed.reservation_id))
        if reservation is None:
            raise UnifiedRuntimeContractError("reservation event references an absent reservationId")
        if reservation.status != "ACTIVE":
            raise UnifiedRuntimeContractError(
                f"{parsed.event_type} requires an ACTIVE reservation"
            )
        if parsed.event_type == "CONSUME":
            if parse_utc_datetime(parsed.event_time) >= parse_utc_datetime(
                reservation.expires_at
            ):
                raise UnifiedRuntimeContractError("cannot consume an expired reservation")
            status: Literal["CONSUMED", "RELEASED", "EXPIRED"] = "CONSUMED"
        elif parsed.event_type == "RELEASE":
            status = "RELEASED"
        else:
            if parse_utc_datetime(parsed.event_time) < parse_utc_datetime(
                reservation.expires_at
            ):
                raise UnifiedRuntimeContractError("EXPIRE is earlier than reservation expiresAt")
            status = "EXPIRED"
        updated = reservation.model_copy(
            update={
                "status": status,
                "reservation_version": reservation.reservation_version + 1,
                "event_time": parsed.event_time,
                "available_at": parsed.available_at,
            }
        )
        next_ledger.reservations = [
            updated if item.reservation_id == updated.reservation_id else item
            for item in next_ledger.reservations
        ]
    next_ledger.reservations.sort(key=lambda item: item.reservation_id)
    next_ledger.processed_event_hashes[parsed.event_id] = event_hash
    next_ledger.ledger_version += 1
    next_ledger.as_of = parsed.event_time
    next_ledger.available_at = parsed.available_at
    next_ledger.ledger_hash = None
    return RiskReservationLedgerV1.model_validate(
        next_ledger.model_dump(mode="json", by_alias=True, exclude_none=True)
    ).with_computed_hash()


def replay_risk_reservation_events(
    initial_ledger: RiskReservationLedgerV1,
    events: Sequence[RiskReservationEventV1 | Mapping[str, Any]],
) -> RiskReservationLedgerV1:
    parsed = [
        item
        if isinstance(item, RiskReservationEventV1)
        else RiskReservationEventV1.model_validate(item)
        for item in events
    ]
    ledger = initial_ledger
    for event in sorted(parsed, key=lambda item: (item.available_at, item.event_id)):
        ledger = apply_risk_reservation_event(ledger, event)
    return ledger


__all__ = [
    "RiskReservationEventType",
    "RiskReservationEventV1",
    "RiskReservationLedgerV1",
    "apply_risk_reservation_event",
    "create_risk_reservation_ledger",
    "replay_risk_reservation_events",
]
