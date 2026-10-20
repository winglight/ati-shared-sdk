"""Pure account identity and diagnostic contracts.

No Redis, broker, clock, account configuration, or trading side effects. Account
numbers enter only the builder and are represented by a full SHA256 fingerprint.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

_SCHEMA = "account-risk-identity.v2"
_FIELDS = ("schemaVersion", "adapter_id", "broker_account_id", "account_fingerprint")


@dataclass(frozen=True)
class AccountRiskHaltState:
    daily_halt: bool
    halt_until: datetime | None
    unknown: bool

    def blocked(self, now: datetime) -> bool:
        # Unknown data is diagnostic, never an additional halt condition.
        return self.daily_halt or bool(self.halt_until and now < self.halt_until)


def parse_account_risk_halt(daily_value: Any, until_value: Any) -> AccountRiskHaltState:
    """Interpret persisted flags identically without rewriting unknown state."""
    def text(value: Any) -> str:
        return value.decode("utf-8").strip() if isinstance(value, bytes) else str(value or "").strip()
    unknown = False
    try:
        daily = text(daily_value)
        unknown = daily not in {"", "0", "1"}
    except (ValueError, UnicodeError):
        daily, unknown = "", True
    try:
        until = text(until_value)
        expiry = datetime.fromisoformat(until) if until else None
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
    except (ValueError, UnicodeError):
        expiry, unknown = None, True
    return AccountRiskHaltState(daily == "1", expiry, unknown)


def _scope_key(canonical: Mapping[str, Any]) -> str:
    return (
        "v2:"
        + hashlib.sha256(
            json.dumps(dict(canonical), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )


def _legacy_scope(canonical: Mapping[str, Any]) -> str:
    logical = canonical["broker_account_id"]
    return (
        f"account:{logical}"
        if logical
        else f"{canonical['adapter_id']}:{canonical['account_fingerprint'][:16]}"
    )


def build_account_risk_scope(
    *,
    adapter_id: str,
    account: str,
    broker_account_id: str | None = None,
    source_binding_verified: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Build the existing canonical v2 key and its non-sensitive metadata."""
    adapter = str(adapter_id or "").strip().lower()
    actual = str(account or "").strip()
    logical = str(broker_account_id or "").strip() or None
    if not adapter or not actual:
        raise ValueError("adapter_id and account are required for global risk scope")
    if logical and source_binding_verified is not True:
        raise ValueError("logical broker account binding is not verified")
    canonical = {
        "schemaVersion": _SCHEMA,
        "adapter_id": adapter,
        "broker_account_id": logical,
        "account_fingerprint": hashlib.sha256(actual.encode("utf-8")).hexdigest(),
    }
    return _scope_key(canonical), {
        **canonical,
        "legacy_scope": _legacy_scope(canonical),
        "sourceBindingVerified": source_binding_verified is True,
    }


def parse_account_risk_scope(scope: str, metadata: Any) -> dict[str, Any] | None:
    """Validate the v2 key/source proof and derive (never trust) legacy scope."""
    try:
        value = json.loads(metadata) if isinstance(metadata, (str, bytes, bytearray)) else metadata
        if not isinstance(value, Mapping):
            return None
        canonical = {key: value.get(key) for key in _FIELDS}
        adapter = canonical["adapter_id"]
        logical = canonical["broker_account_id"]
        fingerprint = canonical["account_fingerprint"]
        if (
            canonical["schemaVersion"] != _SCHEMA
            or not isinstance(adapter, str)
            or not adapter
            or adapter != adapter.strip().lower()
            or (
                logical is not None
                and (not isinstance(logical, str) or not logical or logical != logical.strip())
            )
            or not isinstance(fingerprint, str)
            or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
            or _scope_key(canonical) != scope
            or (logical is not None and value.get("sourceBindingVerified") is not True)
        ):
            return None
        return {**canonical, "legacy_scope": _legacy_scope(canonical)}
    except (TypeError, ValueError, UnicodeError):
        return None


def account_risk_admission_ready(
    identity: Mapping[str, Any] | None,
    initial_equity: Any,
    trade_loss_evidence: Any,
) -> bool:
    """Deprecated diagnostic helper, retained for import compatibility only.

    This evidence summary must not be used as an order admission condition.
    Unknown identity, baseline or history does not create a trading halt.

    ``identity`` must be the output of parse_account_risk_scope. Its logical ID
    proves that parsing required the publisher's strict source-binding marker.
    """
    if not identity or not identity.get("broker_account_id") or isinstance(initial_equity, bool):
        return False
    try:
        baseline = float(initial_equity)
        evidence = (
            trade_loss_evidence.decode("utf-8")
            if isinstance(trade_loss_evidence, bytes)
            else trade_loss_evidence
        )
    except (TypeError, ValueError, UnicodeError):
        return False
    return math.isfinite(baseline) and baseline > 0 and evidence == "VERIFIED"
