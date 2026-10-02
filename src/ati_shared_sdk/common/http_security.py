"""Authentication utilities for the FastAPI backend."""

from __future__ import annotations

import base64
import json
import hmac
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

from fastapi import HTTPException, Request, status

__all__ = [
    "AuthenticatedUser",
    "InvalidTokenError",
    "TokenExpiredError",
    "create_access_token",
    "get_current_user",
    "parse_authorization_header",
    "verify_token",
]


class InvalidTokenError(Exception):
    """Raised when a provided token cannot be decoded or verified."""


class TokenExpiredError(InvalidTokenError):
    """Raised when a decoded token is no longer valid."""


@dataclass(slots=True, frozen=True)
class AuthenticatedUser:
    """Representation of the authenticated request principal."""

    username: str
    roles: tuple[str, ...]
    issued_at: datetime
    expires_at: datetime

    @property
    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _encode_segment(payload: dict[str, object]) -> str:
    return _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))


def _decode_segment(segment: str) -> dict[str, object]:
    try:
        return json.loads(_b64decode(segment))
    except (json.JSONDecodeError, ValueError) as exc:  # pragma: no cover - defensive
        raise InvalidTokenError("Malformed token segment") from exc


def create_access_token(
    username: str,
    *,
    secret: str,
    expire_minutes: int,
    roles: Iterable[str] | None = None,
) -> str:
    """Generate a signed JSON Web Token using only standard-library primitives."""

    roles_tuple = tuple(roles or ())
    now = datetime.now(timezone.utc)
    expiration = now + timedelta(minutes=expire_minutes)

    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": username,
        "roles": list(roles_tuple),
        "iat": int(now.timestamp()),
        "exp": int(expiration.timestamp()),
    }

    signing_input = f"{_encode_segment(header)}.{_encode_segment(payload)}"
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    token = f"{signing_input}.{_b64encode(signature)}"
    return token


def verify_token(token: str, secret: str) -> dict[str, object]:
    """Validate a JWT token and return its payload."""

    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
    except ValueError as exc:  # pragma: no cover - defensive
        raise InvalidTokenError("Token structure is invalid") from exc

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_signature = hmac.new(
        secret.encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).digest()

    actual_signature = _b64decode(signature_b64)
    if not hmac.compare_digest(expected_signature, actual_signature):
        raise InvalidTokenError("Signature verification failed")

    payload = _decode_segment(payload_b64)
    exp = payload.get("exp")
    if not isinstance(exp, int):
        raise InvalidTokenError("Token payload missing expiration")

    if datetime.now(timezone.utc) >= datetime.fromtimestamp(exp, tz=timezone.utc):
        raise TokenExpiredError("Token has expired")

    return payload


def parse_authorization_header(header: str | None) -> str | None:
    """Extract the bearer token from an Authorization header."""

    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


async def get_current_user(request: Request) -> AuthenticatedUser:
    """Dependency that resolves the current authenticated user."""

    app_state = getattr(request.app, "state", None)
    auth_optional = bool(getattr(app_state, "auth_optional", False))

    auth_error = getattr(request.state, "auth_error", None)
    if auth_error and not auth_optional:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail=str(auth_error),
        )

    user = getattr(request.state, "user", None)
    if isinstance(user, AuthenticatedUser) and not user.is_expired:
        return user

    if auth_optional:
        username = getattr(app_state, "anonymous_username", "guest")
        roles = tuple(getattr(app_state, "anonymous_roles", tuple()))
        issued_at = datetime.now(timezone.utc)
        expires_at = issued_at + timedelta(days=3650)
        return AuthenticatedUser(
            username=username,
            roles=roles,
            issued_at=issued_at,
            expires_at=expires_at,
        )

    raise HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
    )
