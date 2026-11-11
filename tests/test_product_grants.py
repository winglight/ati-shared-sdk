import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from ati_shared_sdk.common.product_grants import sign_grant, verify_grant, verify_local_product, encode, ProductGrantError


def fixture():
    key = Ed25519PrivateKey.generate()
    private = encode(key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
    public = encode(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    binding = dict(installationId='install', environmentId='env', tenantId='tenant', userId='user', leaseId='lease', bindingGeneration='generation')
    claims = dict(binding, iss='ati-cloud-platform', aud='ati-local-products', iat=100, nbf=100, exp=200,
                  features={'options': True, 'copilot': False})
    return private, {'current': public}, binding, claims


def test_signature_binding_expiry_and_separate_products():
    private, keys, binding, claims = fixture()
    grant = sign_grant(claims, private_key=private, key_id='current')
    assert verify_grant(grant, public_keys=keys, binding=binding, product='options', now=150) == claims
    for product, clock, owner in [('copilot', 150, binding), ('options', 200, binding),
                                  ('options', 150, dict(binding, userId='other'))]:
        with pytest.raises(ProductGrantError):
            verify_grant(grant, public_keys=keys, binding=owner, product=product, now=clock)
    tampered = dict(grant, payload=grant['payload'][:-1] + ('a' if grant['payload'][-1] != 'a' else 'b'))
    with pytest.raises(ProductGrantError):
        verify_grant(tampered, public_keys=keys, binding=binding, product='options', now=150)
    with pytest.raises(ProductGrantError, match='KEY_UNTRUSTED'):
        verify_grant(grant, public_keys={}, binding=binding, product='options', now=150)
    state = dict(license_state='active', install_id='install', environment_id='env', runtime_lease=dict(
        cloud_lease_id='lease', binding_generation='generation', tenant_id='tenant', user_id='user', license_status='active', product_grant=grant))
    assert verify_local_product(state, public_keys=keys, product='options', now=150)
    state['runtime_lease']['license_status'] = 'revoked'
    with pytest.raises(ProductGrantError):
        verify_local_product(state, public_keys=keys, product='options', now=150)


@pytest.mark.parametrize('field,value', [('aud', 'other'), ('iat', True), ('exp', '200'), ('features', {'options': 1})])
def test_signed_malformed_claims_never_authorize(field, value):
    private, keys, binding, claims = fixture()
    claims[field] = value
    grant = sign_grant(claims, private_key=private, key_id='current')
    with pytest.raises(ProductGrantError):
        verify_grant(grant, public_keys=keys, binding=binding, product='options', now=150)
