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


def test_model_templates_keep_original_terms_without_granting_entry_authority():
    from ati_shared_sdk.common.options.policy_templates import PricingTemplateDefinition, require_execution_template
    from pydantic import ValidationError
    spec=json.loads((Path(__file__).parent/'fixtures/golden-lifecycle.json').read_text())['plan']['spec']
    common=dict(adverse_buffer='0',order_policy=dict(spec['order_policy'],max_adverse_slippage='0'))
    cases=[('T03',dict(threshold=dict(level='600',direction='AT_OR_ABOVE',valid_from=spec['entry_policy']['valid_from'],valid_until=spec['entry_policy']['entry_deadline'])), 'threshold.level'),
        ('T05',dict(profit_cap=dict(target_prices=['603'],iv_shift_decimal='0',minimum_profit_cash='10',round_trip_fee_bound_cash='4',exit_spread_bound_cash='2',cash_basis='TOTAL_GROUPS')), 'profit_cap.minimum_profit_cash')]
    for kind,terms,path in cases:
        definition=dict(schema='option.pricing-template/v1',algorithm_version='model-pricing/1',
            economic_hypothesis='Original model research',falsification_conditions=['Unqualified model inputs'],underlying_scope=['SPY'],
            required_data=['CONTRACT_MASTER','QUOTE','RATES','DIVIDENDS','CALENDAR'],editable_parameters=[path],
            defaults=dict(common,proposal_kind=kind,model_version='american_escrowed_crr.v1',**terms))
        parsed=PricingTemplateDefinition.model_validate(definition)
        assert parsed.model_dump(mode='json',by_alias=True)==definition
        # Installation accepts a validated model template. Actual execution
        # still requires independently reviewed inputs and an entry authority;
        # this function has never constructed either of those objects.
        assert require_execution_template(parsed) is parsed
        with pytest.raises(ValidationError,match='TEMPLATE_ALGORITHM_MISMATCH'):
            PricingTemplateDefinition.model_validate(dict(definition,algorithm_version='quote-boundary/1'))
        with pytest.raises(ValidationError,match='PARAMETER_NOT_EDITABLE'):
            PricingTemplateDefinition.model_validate(dict(definition,editable_parameters=['profit_cap.iv_shift_decimal' if kind=='T03' else 'threshold.level']))
        with pytest.raises(ValidationError):
            PricingTemplateDefinition.model_validate(dict(definition,defaults=dict(definition['defaults'],model_version='untrusted/1')))
