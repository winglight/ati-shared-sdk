"""Explicit service identities for private option/exposure HTTP boundaries.

Credentials are deployment-injected per service. A caller cannot select its
role with a header, and missing configuration never enables anonymous access.
"""

import hmac

from .canonical import strict_json_loads
from .errors import OptionDomainError

SERVICE_NAMES = frozenset({"options", "orders", "risk", "account", "market", "broker-runner", "copilot"})


class OptionServiceAuth:
    def __init__(self, tokens: dict[str, str]):
        if (not isinstance(tokens, dict) or not set(tokens) <= SERVICE_NAMES or
                any(type(value) is not str or len(value) < 32 or any(ord(c) <= 32 or ord(c) >= 127 for c in value) for value in tokens.values()) or
                len(set(tokens.values())) != len(tokens)):
            raise ValueError("Options internal credentials require distinct tokens of at least 32 ASCII characters for known services")
        self._tokens = dict(tokens)

    @classmethod
    def from_json(cls, value: str | None):
        return cls(strict_json_loads(value) if value else {})

    def outbound_token(self, service: str) -> str | None:
        """Deployment wiring only. Never select the outbound role from HTTP input."""
        if service not in SERVICE_NAMES:
            raise ValueError("Unknown options service identity")
        return self._tokens.get(service)

    def authenticate(self, authorization: str | None, *, allowed: frozenset[str]) -> str:
        if not self._tokens:
            raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Options service authentication is not configured.", status=503)
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token or not token.isascii():
            raise OptionDomainError("SERVICE_AUTH_REQUIRED", "A service credential is required.", status=401)
        principal = None
        for name, secret in self._tokens.items():
            if hmac.compare_digest(secret, token):
                principal = name
        if principal is None:
            raise OptionDomainError("SERVICE_AUTH_INVALID", "Invalid service credential.", status=401)
        if principal not in allowed:
            raise OptionDomainError("SERVICE_SCOPE_DENIED", "This service cannot perform the requested operation.", status=403)
        return principal
