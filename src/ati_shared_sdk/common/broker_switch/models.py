"""Stable state and API projections for a broker adapter switch operation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Mapping


class BrokerSwitchStatus(StrEnum):
    GATING = "gating"
    VALIDATING = "validating"
    BLOCKED = "blocked"
    STAGING = "staging"
    RESTARTING_TARGET = "restarting_target"
    VERIFYING_TARGET = "verifying_target"
    REFRESHING_DEPENDENTS = "refreshing_dependents"
    ROLLING_BACK = "rolling_back"
    COMPLETED = "completed"
    FAILED_ROLLED_BACK = "failed_rolled_back"
    FAILED_MANUAL_INTERVENTION = "failed_manual_intervention"

    @property
    def terminal(self) -> bool:
        return self in {
            self.BLOCKED,
            self.COMPLETED,
            self.FAILED_ROLLED_BACK,
            self.FAILED_MANUAL_INTERVENTION,
        }


@dataclass(slots=True, frozen=True)
class BrokerSwitchBlocker:
    code: str
    source: str
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["details"] = {
            str(key): value
            for key, value in self.details.items()
            if str(key).lower() not in {"account", "account_id", "credential", "secret"}
        }
        return payload


@dataclass(slots=True)
class BrokerSwitchOperation:
    operation_id: str
    previous_adapter_id: str
    target_adapter_id: str
    status: BrokerSwitchStatus
    actor: str
    correlation_id: str
    idempotency_key: str
    created_at: str
    updated_at: str
    transition_sequence: int = 0
    blockers: list[BrokerSwitchBlocker] = field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    recovery: dict[str, Any] = field(default_factory=dict)
    authorized_overrides: list[str] = field(default_factory=list)
    override_reason: str | None = None

    @classmethod
    def create(
        cls,
        *,
        operation_id: str,
        previous_adapter_id: str,
        target_adapter_id: str,
        actor: str,
        correlation_id: str,
        idempotency_key: str,
        authorized_overrides: list[str] | None = None,
        override_reason: str | None = None,
    ) -> "BrokerSwitchOperation":
        now = datetime.now(timezone.utc).isoformat()
        return cls(
            operation_id=operation_id,
            previous_adapter_id=previous_adapter_id,
            target_adapter_id=target_adapter_id,
            status=BrokerSwitchStatus.GATING,
            actor=actor,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            created_at=now,
            updated_at=now,
            authorized_overrides=list(authorized_overrides or []),
            override_reason=override_reason,
        )

    def transition(
        self,
        status: BrokerSwitchStatus,
        *,
        blockers: list[BrokerSwitchBlocker] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        recovery: Mapping[str, Any] | None = None,
    ) -> None:
        self.status = status
        self.updated_at = datetime.now(timezone.utc).isoformat()
        self.transition_sequence += 1
        if blockers is not None:
            self.blockers = blockers
        self.error_code = error_code
        self.error_message = error_message
        if recovery is not None:
            self.recovery = dict(recovery)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "previous_adapter_id": self.previous_adapter_id,
            "target_adapter_id": self.target_adapter_id,
            "status": self.status.value,
            "actor": self.actor,
            "correlation_id": self.correlation_id,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "transition_sequence": self.transition_sequence,
            "blockers": [item.to_dict() for item in self.blockers],
            "error_code": self.error_code,
            "error_message": self.error_message,
            "recovery": dict(self.recovery),
            "authorized_overrides": list(self.authorized_overrides),
            "override_reason": self.override_reason,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "BrokerSwitchOperation":
        return cls(
            operation_id=str(payload["operation_id"]),
            previous_adapter_id=str(payload["previous_adapter_id"]),
            target_adapter_id=str(payload["target_adapter_id"]),
            status=BrokerSwitchStatus(str(payload["status"])),
            actor=str(payload.get("actor") or "unknown"),
            correlation_id=str(payload.get("correlation_id") or ""),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            created_at=str(payload["created_at"]),
            updated_at=str(payload["updated_at"]),
            transition_sequence=int(payload.get("transition_sequence") or 0),
            blockers=[
                BrokerSwitchBlocker(
                    code=str(item.get("code") or "broker_switch_preflight_unavailable"),
                    source=str(item.get("source") or "unknown"),
                    message=str(item.get("message") or "Broker switch blocked"),
                    details=dict(item.get("details") or {}),
                )
                for item in payload.get("blockers") or []
                if isinstance(item, Mapping)
            ],
            error_code=(str(payload["error_code"]) if payload.get("error_code") else None),
            error_message=(str(payload["error_message"]) if payload.get("error_message") else None),
            recovery=dict(payload.get("recovery") or {}),
            authorized_overrides=[
                str(item) for item in payload.get("authorized_overrides") or []
            ],
            override_reason=(
                str(payload["override_reason"])
                if payload.get("override_reason")
                else None
            ),
        )
