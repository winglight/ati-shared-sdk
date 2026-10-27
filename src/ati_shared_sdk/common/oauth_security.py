"""Shared OAuth binding and credential-transition predicates.

Storage transactions, current subject qualification and denial publication stay
with each existing identity service. These helpers never grant identity or
trust a request's Host/forwarded headers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from urllib.parse import urlsplit

VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def pkce_s256(verifier: str) -> str:
    """Compute the Studio-compatible S256 challenge; validate syntax separately."""
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )


def valid_pkce_verifier(verifier: str) -> bool:
    return isinstance(verifier, str) and VERIFIER.fullmatch(verifier) is not None


def valid_redirect_uri(value: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
        _ = parts.port
    except (ValueError, TypeError):
        return False
    if (
        not value.isascii()
        or "#" in value
        or parts.netloc.endswith(":")
        or not parts.hostname
        or not parts.netloc
        or parts.fragment
        or parts.username
        or parts.password
        or any(ord(c) < 33 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK)


def configured_origin(value: str) -> str:
    """An explicit trusted origin, never a URL inferred from an incoming request."""
    if not isinstance(value, str) or not value or value != value.rstrip("/"):
        raise ValueError("oauth_origin_unconfigured")
    parts = urlsplit(value)
    if not valid_redirect_uri(value) or parts.path or "?" in value or "#" in value:
        raise ValueError("oauth_origin_invalid")
    if value != value.lower() or not value.startswith(parts.scheme + "://"):
        raise ValueError("oauth_origin_not_canonical")
    return value


def same_binding(
    record: dict, *, client_id: str, resource: str, redirect_uri: str | None = None
) -> bool:
    pairs = [(record.get("clientId"), client_id), (record.get("resource"), resource)]
    if redirect_uri is not None:
        pairs.append((record.get("redirectUri"), redirect_uri))
    return all(
        isinstance(old, str)
        and isinstance(new, str)
        and hmac.compare_digest(old.encode("utf-8"), new.encode("utf-8"))
        for old, new in pairs
    )


def family_active(tokens: list[dict], family_id: str) -> bool:
    return bool(family_id) and not any(
        item.get("familyId") == family_id
        and (
            item.get("status") in {"revoked", "rejected"}
            or item.get("refreshStatus") in {"revoked", "rejected", "expired"}
        )
        for item in tokens
    )


def consume_code(
    record: dict,
    *,
    now: float,
    expires: float,
    client_id: str,
    resource: str,
    redirect_uri: str,
    verifier: str,
) -> bool:
    """Call only inside the owner's atomic credential transaction.

    A failed redemption consumes the code, matching Studio. No qualification
    callback may turn a rejected/used/expired code back into an active code.
    """
    if record.get("status") != "active":
        return False
    record["status"] = "expired" if now >= expires else "rejected"
    return (
        now < expires
        and valid_pkce_verifier(verifier)
        and same_binding(record, client_id=client_id, resource=resource, redirect_uri=redirect_uri)
        and record.get("codeChallengeMethod") == "S256"
        and hmac.compare_digest(str(record.get("codeChallenge") or ""), pkce_s256(verifier))
    )


def refresh_transition(
    record: dict, *, tokens: list[dict], now: float, expires: float, client_id: str, resource: str
) -> str:
    """Binding checks precede replay: strangers cannot revoke another grant."""
    if not same_binding(record, client_id=client_id, resource=resource):
        return "invalid"
    if record.get("refreshStatus") == "used":
        return "replay"
    if (
        record.get("status") != "active"
        or record.get("refreshStatus") != "active"
        or not family_active(tokens, str(record.get("familyId") or ""))
    ):
        return "invalid"
    return "expired" if now >= expires else "rotate"
