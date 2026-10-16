"""Versioned audit endpoint metadata carried by the existing service registry."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Mapping
from urllib.parse import urljoin, urlsplit

from .discovery import ServiceInstance


def resolve_audit_endpoint(
    instance: ServiceInstance | None, contract_name: str, path_key: str
) -> ServiceInstance | None:
    """Resolve a same-origin endpoint, never an URL supplied as a path."""
    if instance is None or instance.status not in (None, "online", "healthy", "ready"):
        return None
    contract = instance.metadata.get(contract_name)
    if not isinstance(contract, Mapping) or contract.get("version") != 1:
        return None
    # Registry hash fields have no Redis TTL. Reject crashed instances whose
    # heartbeat stopped, even if their last status still says online.
    try:
        updated_at = datetime.fromisoformat(instance.updated_at or "")
        max_age = min(300.0, max(5.0, float(contract.get("max_age_seconds", 90))))
        age = (datetime.now(timezone.utc) - updated_at).total_seconds()
    except (TypeError, ValueError):
        return None
    if age < -5 or age > max_age:
        return None
    path = contract.get(path_key)
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return None
    if "\\" in path or any(ord(char) < 32 for char in path):
        return None
    try:
        base = urlsplit(instance.url)
        parsed = urlsplit(path)
    except ValueError:
        return None
    if base.scheme not in ("http", "https") or not base.hostname:
        return None
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        return None
    return ServiceInstance(
        name=instance.name,
        url=urljoin(instance.url.rstrip("/") + "/", path),
        status=instance.status,
        updated_at=instance.updated_at,
    )
