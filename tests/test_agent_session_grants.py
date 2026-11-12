import pytest
from ati_shared_sdk.common.agent_session_grants import sign_peer,verify_peer,AgentPeerError
from ati_shared_sdk.common.product_grants import sign_grant
from test_product_grants import fixture


def test_device_peer_proof_is_target_challenge_owner_expiry_and_domain_bound():
    private,keys,binding,_=fixture()
    claims=dict(iss='ati-cloud-platform',aud='ati-agent-session-peer',purpose='agent-session-v2',iat=100,nbf=100,exp=200,
        targetInstallationId=binding['installationId'],targetEnvironmentId=binding['environmentId'],targetBindingGeneration=binding['bindingGeneration'],
        tenantId=binding['tenantId'],userId=binding['userId'],agentInstallationId='native-device',agentEnvironmentId='native-env',agentDeviceGeneration='native-generation',challenge='c'*48)
    cert=sign_peer(claims,private_key=private,key_id='current')
    assert verify_peer(cert,public_keys=keys,binding=binding,challenge='c'*48,now=150)==claims
    for owner,challenge,clock in [(dict(binding,userId='other'),'c'*48,150),(dict(binding,bindingGeneration='other'),'c'*48,150),(binding,'d'*48,150),(binding,'c'*48,200)]:
        with pytest.raises(AgentPeerError):verify_peer(cert,public_keys=keys,binding=owner,challenge=challenge,now=clock)
    wrong_domain=dict(sign_grant(claims,private_key=private,key_id='current'),version=2)
    with pytest.raises(AgentPeerError,match='INVALID'):verify_peer(wrong_domain,public_keys=keys,binding=binding,challenge='c'*48,now=150)
    claims['exp']=500
    with pytest.raises(AgentPeerError,match='EXPIRED'):verify_peer(sign_peer(claims,private_key=private,key_id='current'),public_keys=keys,binding=binding,challenge='c'*48,now=150)
