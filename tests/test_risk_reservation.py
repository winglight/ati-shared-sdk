from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.risk_reservation import (
    RiskReservationEventV1,
    RiskReservationLedgerV1,
    apply_risk_reservation_event,
    create_risk_reservation_ledger,
    replay_risk_reservation_events,
)


def _reservation() -> dict:
    return {
        "schemaVersion": "portfolio-risk-reservation.v1",
        "reservationId": "risk-reservation:1",
        "reservationVersion": 1,
        "deploymentId": "deployment:pairs:1",
        "strategyIntentId": "strategy-intent:pairs:1",
        "positionGroupId": "position-group:pairs:1",
        "instrumentId": "instrument:MNQ",
        "side": "BUY",
        "quantityDecimal": "1",
        "reservedNotionalDecimal": "40000",
        "reservedMarginDecimal": "4000",
        "status": "ACTIVE",
        "expiresAt": "2026-08-02T01:02:00Z",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:00Z",
    }


def _event(
    event_id: str,
    event_type: str,
    version: int,
    timestamp: str,
    *,
    reservation: dict | None = None,
) -> RiskReservationEventV1:
    return RiskReservationEventV1(
        schemaVersion="risk-reservation-event.v1",
        eventId=event_id,
        eventType=event_type,
        expectedLedgerVersion=version,
        reservationId=None if reservation is not None else "risk-reservation:1",
        reservation=reservation,
        eventTime=timestamp,
        availableAt=timestamp,
    )


def _ledger() -> RiskReservationLedgerV1:
    return create_risk_reservation_ledger(
        ledger_id="risk-reservation-ledger:paper:1",
        account_id="account:paper:1",
        as_of="2026-08-02T01:00:00Z",
    )


def test_create_and_consume_use_monotonic_cas_versions() -> None:
    created = apply_risk_reservation_event(
        _ledger(),
        _event("event:create", "CREATE", 0, "2026-08-02T01:00:01Z", reservation=_reservation()),
    )
    consumed = apply_risk_reservation_event(
        created,
        _event("event:consume", "CONSUME", 1, "2026-08-02T01:01:00Z"),
    )

    assert created.ledger_version == 1
    assert consumed.ledger_version == 2
    assert consumed.reservations[0].status == "CONSUMED"
    assert consumed.reservations[0].reservation_version == 2
    assert consumed.verify_ledger_hash() is True


def test_stale_expected_version_fails_cas() -> None:
    created = apply_risk_reservation_event(
        _ledger(),
        _event("event:create", "CREATE", 0, "2026-08-02T01:00:01Z", reservation=_reservation()),
    )
    with pytest.raises(ValueError, match="CAS conflict"):
        apply_risk_reservation_event(
            created,
            _event("event:release", "RELEASE", 0, "2026-08-02T01:00:10Z"),
        )


def test_event_idempotency_precedes_cas_and_content_conflict_fails() -> None:
    create = _event(
        "event:create",
        "CREATE",
        0,
        "2026-08-02T01:00:01Z",
        reservation=_reservation(),
    )
    created = apply_risk_reservation_event(_ledger(), create)
    replayed = apply_risk_reservation_event(created, create)
    assert replayed is created

    conflicting = create.model_copy(update={"event_time": "2026-08-02T01:00:02Z"})
    with pytest.raises(ValueError, match="different content"):
        apply_risk_reservation_event(created, conflicting)


def test_expire_requires_ttl_and_consume_rejects_expired_time() -> None:
    created = apply_risk_reservation_event(
        _ledger(),
        _event("event:create", "CREATE", 0, "2026-08-02T01:00:01Z", reservation=_reservation()),
    )
    with pytest.raises(ValueError, match="earlier than"):
        apply_risk_reservation_event(
            created,
            _event("event:expire:early", "EXPIRE", 1, "2026-08-02T01:01:59Z"),
        )
    with pytest.raises(ValueError, match="consume an expired"):
        apply_risk_reservation_event(
            created,
            _event("event:consume:late", "CONSUME", 1, "2026-08-02T01:02:00Z"),
        )

    expired = apply_risk_reservation_event(
        created,
        _event("event:expire", "EXPIRE", 1, "2026-08-02T01:02:00Z"),
    )
    assert expired.reservations[0].status == "EXPIRED"


def test_restart_roundtrip_and_shuffled_replay_have_same_hash() -> None:
    events = [
        _event("event:create", "CREATE", 0, "2026-08-02T01:00:01Z", reservation=_reservation()),
        _event("event:release", "RELEASE", 1, "2026-08-02T01:01:00Z"),
    ]
    expected = replay_risk_reservation_events(_ledger(), events)
    restored = RiskReservationLedgerV1.model_validate(
        _ledger().model_dump(mode="json", by_alias=True)
    )
    actual = replay_risk_reservation_events(restored, list(reversed(events)))
    assert actual.ledger_hash == expected.ledger_hash


def test_ledger_hash_detects_persisted_drift() -> None:
    ledger = apply_risk_reservation_event(
        _ledger(),
        _event("event:create", "CREATE", 0, "2026-08-02T01:00:01Z", reservation=_reservation()),
    )
    payload = deepcopy(ledger.model_dump(mode="json", by_alias=True))
    payload["reservations"][0]["reservedNotionalDecimal"] = "50000"
    with pytest.raises(ValueError, match="ledgerHash"):
        RiskReservationLedgerV1.model_validate(payload)
