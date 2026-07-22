"""Redis-backed lock, gate, operation and selection writer."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from .models import BrokerSwitchOperation


class BrokerSwitchStoreError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True, frozen=True)
class BrokerSwitchStoreKeys:
    selection: str = "broker_runner:active_adapter_id"
    lock: str = "broker_adapter_switch:lock"
    gate: str = "broker_adapter_switch:gate"
    current: str = "broker_adapter_switch:current"
    operation_prefix: str = "broker_adapter_switch:operation:"
    idempotency_prefix: str = "broker_adapter_switch:idempotency:"
    execution_mode_prefix: str = "broker_runner:execution_mode:"


_COMPARE_DELETE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""
_COMPARE_PEXPIRE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""
_COMPARE_SET = """
local current = redis.call('get', KEYS[1])
if (current == false and ARGV[1] == '') or current == ARGV[1] then
  redis.call('set', KEYS[1], ARGV[2])
  return 1
end
return 0
"""


class BrokerSwitchStore:
    def __init__(
        self,
        redis_manager: Any,
        *,
        keys: BrokerSwitchStoreKeys | None = None,
        lock_ttl_ms: int = 180_000,
        retention_seconds: int = 604_800,
    ) -> None:
        self._manager = redis_manager
        self.keys = keys or BrokerSwitchStoreKeys()
        self.lock_ttl_ms = max(int(lock_ttl_ms), 1_000)
        self.retention_seconds = max(int(retention_seconds), 60)

    async def _client(self) -> Any:
        try:
            return await self._manager.get_client()
        except Exception as exc:
            raise BrokerSwitchStoreError(
                "broker_switch_preflight_unavailable",
                "Broker switch Redis state store is unavailable",
            ) from exc

    @staticmethod
    def _decode(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="strict")
        return str(value)

    async def acquire_lock(self, token: str) -> bool:
        client = await self._client()
        return bool(await client.set(self.keys.lock, token, nx=True, px=self.lock_ttl_ms))

    async def renew_lock(self, token: str) -> bool:
        client = await self._client()
        return bool(await client.eval(_COMPARE_PEXPIRE, 1, self.keys.lock, token, self.lock_ttl_ms))

    async def release_lock(self, token: str) -> bool:
        client = await self._client()
        return bool(await client.eval(_COMPARE_DELETE, 1, self.keys.lock, token))

    async def read_selection(self) -> str | None:
        return self._decode(await (await self._client()).get(self.keys.selection))

    async def compare_and_set_selection(self, previous: str | None, target: str) -> bool:
        client = await self._client()
        return bool(
            await client.eval(
                _COMPARE_SET,
                1,
                self.keys.selection,
                previous or "",
                target,
            )
        )

    def execution_mode_key(self, profile_id: str) -> str:
        normalized = str(profile_id).strip()
        if not normalized:
            raise BrokerSwitchStoreError(
                "broker_execution_mode_profile_required",
                "Broker execution-mode profile id is required",
            )
        return f"{self.keys.execution_mode_prefix}{normalized}"

    async def read_execution_mode(self, profile_id: str) -> str | None:
        key = self.execution_mode_key(profile_id)
        value = self._decode(await (await self._client()).get(key))
        if value is None:
            return None
        normalized = value.strip()
        if normalized not in {"dry_run", "read_only", "provider_api"}:
            raise BrokerSwitchStoreError(
                "broker_execution_mode_invalid",
                f"Persisted execution mode is invalid for {profile_id}",
            )
        return normalized

    async def compare_and_set_execution_mode(
        self, profile_id: str, previous: str | None, target: str
    ) -> bool:
        normalized = str(target).strip()
        if normalized not in {"dry_run", "read_only", "provider_api"}:
            raise BrokerSwitchStoreError(
                "broker_execution_mode_invalid",
                f"Unsupported execution mode: {target}",
            )
        client = await self._client()
        return bool(
            await client.eval(
                _COMPARE_SET,
                1,
                self.execution_mode_key(profile_id),
                previous or "",
                normalized,
            )
        )

    async def compare_and_delete_execution_mode(
        self, profile_id: str, expected: str
    ) -> bool:
        client = await self._client()
        return bool(
            await client.eval(
                _COMPARE_DELETE,
                1,
                self.execution_mode_key(profile_id),
                str(expected).strip(),
            )
        )

    async def read_gate(self) -> dict[str, Any] | None:
        raw = self._decode(await (await self._client()).get(self.keys.gate))
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise BrokerSwitchStoreError(
                "broker_switch_preflight_unavailable", "Broker switch gate is invalid"
            ) from exc
        return dict(payload) if isinstance(payload, Mapping) else None

    async def create_gate(self, payload: Mapping[str, Any]) -> bool:
        client = await self._client()
        encoded = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True)
        return bool(await client.set(self.keys.gate, encoded, nx=True))

    async def clear_gate(self, operation_id: str) -> bool:
        gate = await self.read_gate()
        if gate is None:
            return True
        if str(gate.get("operation_id") or "") != operation_id:
            return False
        client = await self._client()
        encoded = json.dumps(gate, separators=(",", ":"), sort_keys=True)
        return bool(await client.eval(_COMPARE_DELETE, 1, self.keys.gate, encoded))

    async def save_operation(self, operation: BrokerSwitchOperation) -> None:
        client = await self._client()
        encoded = json.dumps(operation.to_dict(), separators=(",", ":"), sort_keys=True)
        key = f"{self.keys.operation_prefix}{operation.operation_id}"
        pipe = client.pipeline(transaction=True)
        pipe.set(key, encoded, ex=self.retention_seconds)
        pipe.set(self.keys.current, operation.operation_id)
        await pipe.execute()

    async def get_operation(self, operation_id: str) -> BrokerSwitchOperation | None:
        key = f"{self.keys.operation_prefix}{operation_id}"
        raw = self._decode(await (await self._client()).get(key))
        if raw is None:
            return None
        return BrokerSwitchOperation.from_dict(json.loads(raw))

    async def get_current_operation(self) -> BrokerSwitchOperation | None:
        operation_id = self._decode(await (await self._client()).get(self.keys.current))
        return await self.get_operation(operation_id) if operation_id else None

    async def claim_idempotency(self, key: str, target: str, operation_id: str) -> tuple[bool, str | None, str | None]:
        client = await self._client()
        redis_key = f"{self.keys.idempotency_prefix}{key}"
        payload = json.dumps({"target": target, "operation_id": operation_id}, separators=(",", ":"), sort_keys=True)
        created = bool(await client.set(redis_key, payload, nx=True, ex=self.retention_seconds))
        if created:
            return True, operation_id, target
        existing = self._decode(await client.get(redis_key))
        data = json.loads(existing or "{}")
        return False, str(data.get("operation_id") or "") or None, str(data.get("target") or "") or None

    async def release_idempotency(self, key: str, target: str, operation_id: str) -> bool:
        client = await self._client()
        redis_key = f"{self.keys.idempotency_prefix}{key}"
        payload = json.dumps(
            {"target": target, "operation_id": operation_id},
            separators=(",", ":"),
            sort_keys=True,
        )
        return bool(await client.eval(_COMPARE_DELETE, 1, redis_key, payload))
