"""The template transport accepts only trusted declarative policy definitions."""
import json
from datetime import datetime,timezone,timedelta
from pathlib import Path
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ati_shared_sdk.common.options.canonical import digest,canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exchange import ExchangeAudience,SelectionExchangeVerifier,TrustedExchangeKey,encode,decode
from ati_shared_sdk.common.options.template_exchange import TemplatePackage,sign_template_package,verify_template_package


def test_signed_template_scope_hash_algorithm_and_expiry():
    spec=json.loads((Path(__file__).parent/'fixtures/golden-lifecycle.json').read_text())['plan']['spec']
    definition=dict(schema='option.pricing-template/v1',algorithm_version='quote-boundary/1',
        economic_hypothesis='Explicit quote boundary',falsification_conditions=['Missing quotes'],underlying_scope=['SPY'],
        required_data=['CONTRACT_MASTER','QUOTE'],editable_parameters=['adverse_buffer'],
        defaults=dict(adverse_buffer='0',order_policy=dict(spec['order_policy'],max_adverse_slippage='0')))
    now=datetime.now(timezone.utc);key=Ed25519PrivateKey.generate()
    payload=TemplatePackage.model_validate(dict(schema='option.template-package/v1',iss='studio',aud='local',tenant_id='tenant',instance_id='instance',environment='PAPER',
        jti='package',iat=int(now.timestamp()),nbf=int(now.timestamp()),exp=int(now.timestamp())+60,template_id='pricing',version=1,name='Pricing',
        content_hash=digest(dict(kind='PRICING',definition=definition)),definition=definition,certification='RESEARCH_ONLY',publication=dict(review_note='Reviewed')))
    verifier=SelectionExchangeVerifier(ExchangeAudience('tenant','instance','PAPER','local'),{'key':TrustedExchangeKey('studio',key.public_key())},clock=lambda:now)
    signed=sign_template_package(payload,private_key=key,kid='key')
    assert verify_template_package(signed,verifier).pin()['content_hash']==digest(dict(kind='PRICING',definition=definition))
    first,second,signature=signed.jws.split('.')
    tampered=json.loads(decode(second));tampered['definition']['defaults']['adverse_buffer']='1'
    with pytest.raises(OptionDomainError,match='EXCHANGE_SIGNATURE_INVALID'):
        verify_template_package(signed.model_copy(update=dict(jws=first+'.'+encode(canonical_bytes(tampered))+'.'+signature)),verifier)
    verifier.clock=lambda:now+timedelta(seconds=61)
    with pytest.raises(OptionDomainError,match='TEMPLATE_PACKAGE_EXPIRED'):verify_template_package(signed,verifier)
    verifier.clock=lambda:now;verifier.audience=ExchangeAudience('tenant','other','PAPER','local')
    with pytest.raises(OptionDomainError,match='EXCHANGE_AUDIENCE_MISMATCH'):verify_template_package(signed,verifier)
    from pydantic import ValidationError
    tampered['definition']['algorithm_version']='arbitrary-code/1'
    with pytest.raises(ValidationError):TemplatePackage.model_validate(tampered)
