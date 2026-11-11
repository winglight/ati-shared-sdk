"""Cloud-signed optional product rights, separate from local core capabilities."""
from __future__ import annotations

import base64
import json
import time
from collections.abc import Mapping
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PRODUCTS = frozenset({'options', 'copilot'})
AUDIENCE = 'ati-local-products'
ISSUER = 'ati-cloud-platform'
DOMAIN = b'ati.optional-products/1\x00'


class ProductGrantError(ValueError):
    """Stable public rejection code; never include credentials in the error."""


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


def decode(value: str) -> bytes:
    if not isinstance(value, str) or len(value) > 65536:
        raise ProductGrantError('PRODUCT_GRANT_INVALID')
    try:
        return base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except (ValueError, TypeError):
        raise ProductGrantError('PRODUCT_GRANT_INVALID') from None


def sign_grant(claims: Mapping, *, private_key: str, key_id: str) -> dict:
    if not key_id or len(key_id) > 128:
        raise ProductGrantError('PRODUCT_GRANT_KEY_INVALID')
    payload = encode(json.dumps(dict(claims), sort_keys=True, separators=(',', ':'), allow_nan=False).encode())
    key = Ed25519PrivateKey.from_private_bytes(decode(private_key))
    signature = key.sign(DOMAIN + key_id.encode() + b'\x00' + payload.encode())
    return {'version': 1, 'keyId': key_id, 'payload': payload, 'signature': encode(signature)}


def verify_grant(envelope: Mapping, *, public_keys: Mapping[str, str], binding: Mapping,
                 product: str, now: int | None = None) -> dict:
    if product not in PRODUCTS:
        raise ProductGrantError('PRODUCT_UNKNOWN')
    if not isinstance(envelope, Mapping) or envelope.get('version') != 1:
        raise ProductGrantError('PRODUCT_GRANT_REQUIRED')
    kid = envelope.get('keyId')
    if not isinstance(kid, str) or kid not in public_keys:
        raise ProductGrantError('PRODUCT_GRANT_KEY_UNTRUSTED')
    try:
        payload = envelope['payload']
        key = Ed25519PublicKey.from_public_bytes(decode(public_keys[kid]))
        key.verify(decode(envelope['signature']), DOMAIN + kid.encode() + b'\x00' + payload.encode())
        claims = json.loads(decode(payload))
    except (KeyError, ValueError, TypeError, AttributeError, InvalidSignature):
        raise ProductGrantError('PRODUCT_GRANT_INVALID') from None
    if not isinstance(claims, dict) or claims.get('iss') != ISSUER or claims.get('aud') != AUDIENCE:
        raise ProductGrantError('PRODUCT_GRANT_AUDIENCE_INVALID')
    clock = int(time.time()) if now is None else now
    if (any(type(claims.get(field)) is not int for field in ('iat', 'nbf', 'exp'))
            or claims['iat'] > clock or claims['nbf'] > clock or claims['exp'] <= clock
            or claims['exp'] <= claims['iat']):
        raise ProductGrantError('PRODUCT_GRANT_EXPIRED')
    expected = {name: binding.get(name) for name in ('installationId', 'environmentId', 'tenantId', 'userId', 'leaseId', 'bindingGeneration')}
    if any(not isinstance(value, str) or not value or claims.get(name) != value for name, value in expected.items()):
        raise ProductGrantError('PRODUCT_GRANT_BINDING_CHANGED')
    if not isinstance(claims.get('features'), dict) or claims['features'].get(product) is not True:
        raise ProductGrantError('PRODUCT_NOT_ENTITLED')
    return claims


def verify_local_product(state: Mapping, *, public_keys: Mapping[str, str], product: str,
                         now: int | None = None) -> dict:
    lease = state.get('runtime_lease') or {}
    if (state.get('license_state') not in {'active', 'trialing'} or not state.get('environment_id')
            or lease.get('license_status') != 'active'):
        raise ProductGrantError('PRODUCT_CLOUD_BINDING_REQUIRED')
    return verify_grant(lease.get('product_grant'), public_keys=public_keys, product=product, now=now,
        binding={'installationId': state.get('install_id'), 'environmentId': state.get('environment_id'),
                 'tenantId': lease.get('tenant_id'), 'userId': lease.get('user_id'),
                 'leaseId': lease.get('cloud_lease_id'), 'bindingGeneration': lease.get('binding_generation')})
