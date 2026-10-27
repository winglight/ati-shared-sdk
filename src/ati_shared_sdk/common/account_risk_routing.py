"""Canonical Redis routing for an already authorized logical account.

The caller establishes ownership/target from its trusted server context. This
resolver never treats an arbitrary client-supplied ID as authorization and never
falls back to a different account merely because an adapter is now connected.
"""
import json
from typing import Any, Mapping


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    return str(value or "").strip()


async def resolve_account_risk_scope(client: Any, broker_account_id: str) -> str | None:
    normalized = _text(broker_account_id)
    if not normalized:
        return None
    scope = _text(await client.get(f"risk:global:broker_account_scope:{normalized}"))
    legacy_scope = f"account:{normalized}"
    if not scope or scope == legacy_scope:
        active = _text(await client.get("risk:global:active_scope"))
        try:
            metadata = json.loads(await client.get(f"risk:global:scope_identity:{active}") or "{}") if active else {}
        except (TypeError, ValueError):
            metadata = {}
        if (isinstance(metadata, Mapping)
                and (metadata.get("routing_broker_account_id") or metadata.get("broker_account_id")) == normalized):
            return active
        return legacy_scope
    return scope
