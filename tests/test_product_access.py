from copy import deepcopy
import pytest
from ati_shared_sdk.common.product_access import ProductAccess
from ati_shared_sdk.common.product_grants import sign_grant,ProductGrantError
from test_product_grants import fixture


def test_current_snapshot_and_key_rotation_do_not_extend_rights(monkeypatch):
    monkeypatch.setattr('ati_shared_sdk.common.product_grants.time.time',lambda:150)
    private,keys,binding,claims=fixture()
    state=dict(license_state='active',install_id='install',environment_id='env',runtime_lease=dict(
        cloud_lease_id='lease',binding_generation='generation',tenant_id='tenant',user_id='user',license_status='active',
        product_grant=sign_grant(claims,private_key=private,key_id='current')))
    access=ProductAccess(lambda:deepcopy(state),lambda:keys)
    assert access.allowed('options') and not access.allowed('copilot')
    keys['next']=keys['current']
    state['runtime_lease']['product_grant']=sign_grant(claims,private_key=private,key_id='next')
    del keys['current']
    assert access.allowed('options')
    keys.clear()
    assert not access.allowed('options')
    with pytest.raises(ProductGrantError,match='TRUST_UNCONFIGURED'):access.require('options')


def test_authority_read_failure_is_not_implicit_approval():
    def broken():raise RuntimeError('sensitive service diagnostic')
    access=ProductAccess(broken,lambda:{'test':'key'})
    assert not access.allowed('options')
    with pytest.raises(ProductGrantError,match='^PRODUCT_AUTHORITY_UNAVAILABLE$'):access.require('options')
