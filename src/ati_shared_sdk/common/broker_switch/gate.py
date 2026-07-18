"""Fail-closed reader used by services before starting trading side effects."""

from __future__ import annotations

import json
from typing import Any, Mapping


class BrokerSwitchGateError(RuntimeError):
    def __init__(self, code: str, message: str, *, operation_id: str | None = None, correlation_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.operation_id = operation_id
        self.correlation_id = correlation_id

    def to_payload(self) -> dict[str, str]:
        return {
            key: value
            for key, value in {
                "code": self.code,
                "message": str(self),
                "operation_id": self.operation_id,
                "correlation_id": self.correlation_id,
            }.items()
            if value
        }


class BrokerSwitchGateReader:
    def __init__(self, redis_manager: Any, *, enabled: bool, key: str = "broker_adapter_switch:gate") -> None:
        self._manager = redis_manager
        self.enabled = bool(enabled)
        self.key = key

    async def read(self) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        if self._manager is None:
            raise BrokerSwitchGateError(
                "broker_adapter_switch_gate_unavailable",
                "Broker adapter switch gate cannot be verified",
            )
        try:
            client = await self._manager.get_client()
            raw = await client.get(self.key)
        except Exception as exc:
            raise BrokerSwitchGateError(
                "broker_adapter_switch_gate_unavailable",
                "Broker adapter switch gate cannot be verified",
            ) from exc
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="strict")
        try:
            payload = json.loads(str(raw))
        except (TypeError, ValueError) as exc:
            raise BrokerSwitchGateError(
                "broker_adapter_switch_gate_unavailable",
                "Broker adapter switch gate state is invalid",
            ) from exc
        if not isinstance(payload, Mapping):
            raise BrokerSwitchGateError(
                "broker_adapter_switch_gate_unavailable",
                "Broker adapter switch gate state is invalid",
            )
        return dict(payload)

    async def ensure_side_effect_allowed(self) -> None:
        gate = await self.read()
        if gate is None:
            return
        raise BrokerSwitchGateError(
            "broker_adapter_switch_in_progress",
            "Broker adapter switch is in progress",
            operation_id=str(gate.get("operation_id") or "") or None,
            correlation_id=str(gate.get("correlation_id") or "") or None,
        )
