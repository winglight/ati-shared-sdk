"""Pure Ed25519 compact JWS transport for the frozen selection exchange."""

import base64
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import ValidationError

from .account_evidence import EvidenceModel, Identifier
from .canonical import canonical_bytes
from .errors import OptionDomainError, require
from .models import JWSProtectedHeader, SelectionBundlePayload


class SelectionEnvelope(EvidenceModel):
    transport_version: Literal["1.0"]
    content_type: Literal["application/ati-options+json"]
    jws: str
    request_id: Identifier


@dataclass(frozen=True)
class ExchangeAudience:
    tenant_id: str
    instance_id: str
    environment: str
    audience: str

    def __post_init__(self):
        require(all(type(value) is str and value for value in (self.tenant_id, self.instance_id, self.audience))
                and self.environment in {"PAPER", "LIVE"}, "EXCHANGE_SCOPE_UNCONFIGURED", "An explicit installation audience is required.")


@dataclass(frozen=True)
class TrustedExchangeKey:
    issuer: str
    public_key: Ed25519PublicKey
    revoked: bool = False

    def __post_init__(self):
        require(bool(self.issuer) and isinstance(self.public_key, Ed25519PublicKey) and type(self.revoked) is bool,
                "EXCHANGE_KEY_INVALID", "Configure an issuer-bound Ed25519 public key.")


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def decode(value: str) -> bytes:
    require(bool(re.fullmatch(r"[A-Za-z0-9_-]+", value)), "EXCHANGE_ENCODING_INVALID", "Compact JWS requires unpadded base64url segments.")
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise OptionDomainError("EXCHANGE_ENCODING_INVALID", "Invalid base64url segment.") from exc
    require(encode(raw) == value, "EXCHANGE_ENCODING_INVALID", "Base64url must use its canonical encoding.")
    return raw


def sign_selection_bundle(payload, *, private_key, kid, request_id):
    require(isinstance(private_key, Ed25519PrivateKey), "EXCHANGE_KEY_INVALID", "Selection signing requires Ed25519.")
    checked = SelectionBundlePayload.model_validate(payload.model_dump(mode="json", by_alias=True))
    header = JWSProtectedHeader(alg="EdDSA", kid=kid, typ="ati-options+jws")
    first = encode(canonical_bytes(header.model_dump(mode="json")))
    second = encode(canonical_bytes(checked.model_dump(mode="json", by_alias=True)))
    signature = private_key.sign((first + "." + second).encode("ascii"))
    return SelectionEnvelope(transport_version="1.0", content_type="application/ati-options+json",
        jws=first + "." + second + "." + encode(signature), request_id=request_id)


class SelectionExchangeVerifier:
    def __init__(self, audience: ExchangeAudience, keys: Mapping[str, TrustedExchangeKey], *, clock=None, skew_seconds=30):
        require(type(skew_seconds) is int and 0 <= skew_seconds <= 30 and bool(keys),
                "EXCHANGE_TRUST_UNCONFIGURED", "Trusted exchange keys and a maximum 30 second skew are required.")
        self.audience, self.keys, self.skew_seconds = audience, dict(keys), skew_seconds
        require(all(type(kid) is str and kid and isinstance(key, TrustedExchangeKey) for kid, key in self.keys.items()),
                "EXCHANGE_KEY_INVALID", "Every trusted kid must bind an explicit issuer and public key.")
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def verify(self, envelope):
        from .canonical import strict_json_loads
        envelope = SelectionEnvelope.model_validate(envelope.model_dump(mode="json"))
        require(len(envelope.jws) <= 1024 * 1024, "EXCHANGE_TOO_LARGE", "Selection JWS is bounded to 1 MiB.")
        segments = envelope.jws.split(".")
        require(len(segments) == 3, "EXCHANGE_ENCODING_INVALID", "A compact JWS has three segments.")
        first, second, signature = segments
        try:
            header = JWSProtectedHeader.model_validate(strict_json_loads(decode(first)))
        except ValidationError as exc:
            raise OptionDomainError("EXCHANGE_HEADER_INVALID", "Only the frozen EdDSA protected header is permitted.") from exc
        key = self.keys.get(header.kid)
        require(key is not None and not key.revoked, "EXCHANGE_KEY_UNTRUSTED", "The signing key is unknown or revoked.")
        raw_signature = decode(signature)
        raw = decode(second)
        require(len(raw_signature) == 64, "EXCHANGE_SIGNATURE_INVALID", "Ed25519 signatures are 64 bytes.")
        try:
            key.public_key.verify(raw_signature, (first + "." + second).encode("ascii"))
        except InvalidSignature as exc:
            raise OptionDomainError("EXCHANGE_SIGNATURE_INVALID", "Selection signature verification failed.") from exc
        try:
            payload = SelectionBundlePayload.model_validate(strict_json_loads(raw))
        except ValidationError as exc:
            raise OptionDomainError("EXCHANGE_PAYLOAD_INVALID", "Only the frozen production selection bundle is permitted.") from exc
        require(raw == canonical_bytes(payload.model_dump(mode="json", by_alias=True)),
                "EXCHANGE_PAYLOAD_INVALID", "Signed selection payload must be RFC8785 canonical JSON.")
        wanted = self.audience
        require(payload.iss == key.issuer and (payload.aud, payload.tenant_id, payload.instance_id, payload.environment)
                == (wanted.audience, wanted.tenant_id, wanted.instance_id, wanted.environment),
                "EXCHANGE_AUDIENCE_MISMATCH", "Bundle issuer or installation audience differs from trusted configuration.")
        now = self.clock()
        require(now.tzinfo is not None, "TIME_INVALID", "Verifier clock must be timezone aware.")
        seconds, skew = now.timestamp(), self.skew_seconds
        require(0 <= payload.iat < payload.exp and 0 <= payload.nbf < payload.exp and payload.iat <= seconds + skew
                and payload.nbf <= seconds + skew and seconds < payload.exp + skew,
                "BUNDLE_EXPIRED", "Bundle is not currently valid.")
        require([item.selection_id for item in payload.selections] == sorted(item.selection_id for item in payload.selections),
                "EXCHANGE_PAYLOAD_INVALID", "Selections must be sorted by their immutable identity.")
        return payload
