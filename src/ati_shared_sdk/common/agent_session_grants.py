"""Short-lived Cloud device proof for a target-bound Agent v2 handshake.

This certificate proves a device binding, never business execution permission.
Every Copilot operation still requires current product and local user authority.
"""
import json
import time
from collections.abc import Mapping
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey,Ed25519PublicKey
from .product_grants import encode,decode

DOMAIN=b'ati.agent-session-peer/2\x00'
AUDIENCE='ati-agent-session-peer'


class AgentPeerError(ValueError):pass


def sign_peer(claims,*,private_key,key_id):
    if not isinstance(key_id,str) or not 1<=len(key_id)<=128:raise AgentPeerError('AGENT_PEER_SIGNER_INVALID')
    try:
        payload=encode(json.dumps(claims,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
        signature=Ed25519PrivateKey.from_private_bytes(decode(private_key)).sign(DOMAIN+key_id.encode()+b'\x00'+payload.encode())
        return dict(version=2,keyId=key_id,payload=payload,signature=encode(signature))
    except (ValueError,TypeError):raise AgentPeerError('AGENT_PEER_SIGNER_INVALID') from None


def verify_peer(envelope,*,public_keys,binding,challenge,now=None):
    if not isinstance(envelope,Mapping) or type(envelope.get('version')) is not int or envelope['version']!=2:
        raise AgentPeerError('AGENT_PEER_CERTIFICATE_REQUIRED')
    try:
        kid=envelope['keyId'];payload=envelope['payload']
        if not isinstance(kid,str) or kid not in public_keys:raise AgentPeerError('AGENT_PEER_KEY_UNTRUSTED')
        if not isinstance(payload,str) or len(payload)>16000:raise ValueError()
        Ed25519PublicKey.from_public_bytes(decode(public_keys[kid])).verify(decode(envelope['signature']),DOMAIN+kid.encode()+b'\x00'+payload.encode())
        claims=json.loads(decode(payload))
    except AgentPeerError:raise
    except (ValueError,TypeError,KeyError,AttributeError,InvalidSignature):raise AgentPeerError('AGENT_PEER_CERTIFICATE_INVALID') from None
    if not isinstance(claims,dict) or claims.get('iss')!='ati-cloud-platform' or claims.get('aud')!=AUDIENCE or claims.get('purpose')!='agent-session-v2':
        raise AgentPeerError('AGENT_PEER_AUDIENCE_INVALID')
    clock=int(time.time()) if now is None else now
    if (any(type(claims.get(key)) is not int for key in ('iat','nbf','exp')) or claims['iat']>clock or claims['nbf']>clock
        or claims['exp']<=clock or not 0<claims['exp']-claims['iat']<=300):raise AgentPeerError('AGENT_PEER_EXPIRED')
    if not isinstance(challenge,str) or not 32<=len(challenge)<=128 or claims.get('challenge')!=challenge:
        raise AgentPeerError('AGENT_PEER_CHALLENGE_CHANGED')
    fields={'targetInstallationId':'installationId','targetEnvironmentId':'environmentId','targetBindingGeneration':'bindingGeneration','tenantId':'tenantId','userId':'userId'}
    if any(not isinstance(binding.get(source),str) or not binding[source] or claims.get(target)!=binding[source] for target,source in fields.items()):
        raise AgentPeerError('AGENT_PEER_BINDING_CHANGED')
    if any(not isinstance(claims.get(key),str) or not claims[key] or len(claims[key])>256 for key in ('agentInstallationId','agentEnvironmentId','agentDeviceGeneration')):
        raise AgentPeerError('AGENT_PEER_DEVICE_INVALID')
    return claims
