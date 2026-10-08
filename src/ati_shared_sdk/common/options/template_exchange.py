"""Signed declarative template packages; publication never grants execution."""
from datetime import datetime, timezone
from typing import Annotated, Literal
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import Field, ValidationError, model_validator
from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import canonical_bytes, digest, strict_json_loads
from .errors import OptionDomainError, require
from .exchange import encode, decode
from .policy_templates import PricingTemplateDefinition, TimingTemplateDefinition, ExitTemplateDefinition, SCHEMA_KINDS

PolicyDefinition = Annotated[PricingTemplateDefinition | TimingTemplateDefinition | ExitTemplateDefinition,
    Field(discriminator='schema_')]

class TemplatePackage(EvidenceModel):
    schema_: Literal['option.template-package/v1'] = Field(alias='schema')
    kind: Literal['POLICY_TEMPLATE'] = 'POLICY_TEMPLATE'
    iss: Identifier
    aud: Identifier
    tenant_id: Identifier
    instance_id: Identifier
    environment: Literal['PAPER','LIVE']
    jti: Identifier
    iat: int = Field(ge=0)
    nbf: int = Field(ge=0)
    exp: int = Field(ge=1)
    template_id: Identifier
    version: int = Field(ge=1,le=2**53-1)
    name: str = Field(min_length=1,max_length=120)
    content_hash: Hash
    definition: PolicyDefinition
    certification: Literal['RESEARCH_ONLY','PUBLISHED']
    publication: dict = Field(max_length=20)

    @model_validator(mode='after')
    def content(self):
        require(self.iat < self.exp and self.nbf < self.exp,'TEMPLATE_PACKAGE_INVALID','Invalid package validity interval.')
        require(digest(dict(kind=SCHEMA_KINDS[self.definition.schema_],definition=self.definition.model_dump(mode='json',by_alias=True))) == self.content_hash,
            'TEMPLATE_HASH_MISMATCH','Template definition differs from its immutable pin.')
        return self

    def pin(self):
        return dict(template_id=self.template_id,version=self.version,kind=SCHEMA_KINDS[self.definition.schema_],content_hash=self.content_hash)

class TemplateEnvelope(EvidenceModel):
    content_type: Literal['application/ati-option-template+json'] = 'application/ati-option-template+json'
    transport_version: Literal['1.0'] = '1.0'
    jws: str = Field(max_length=1024*1024)

class TemplateHeader(EvidenceModel):
    alg: Literal['EdDSA'] = 'EdDSA'
    typ: Literal['ati-option-template+jws'] = 'ati-option-template+jws'
    kid: Identifier


def sign_template_package(payload, *, private_key, kid):
    require(isinstance(private_key,Ed25519PrivateKey),'EXCHANGE_KEY_INVALID','Template signing requires Ed25519.')
    payload=TemplatePackage.model_validate(payload.model_dump(mode='json',by_alias=True))
    first=encode(canonical_bytes(TemplateHeader(kid=kid).model_dump(mode='json')))
    second=encode(canonical_bytes(payload.model_dump(mode='json',by_alias=True)))
    signature=private_key.sign((first+'.'+second).encode('ascii'))
    return TemplateEnvelope(jws=first+'.'+second+'.'+encode(signature))


def verify_template_package(envelope, verifier):
    require(verifier is not None,'EXCHANGE_TRUST_UNCONFIGURED','Configure installation signing trust first.')
    envelope=TemplateEnvelope.model_validate(envelope.model_dump(mode='json'))
    parts=envelope.jws.split('.')
    require(len(parts)==3,'EXCHANGE_ENCODING_INVALID','A compact JWS has three segments.')
    first,second,signature=parts
    try:
        header=TemplateHeader.model_validate(strict_json_loads(decode(first)))
    except ValidationError as exc:
        raise OptionDomainError('EXCHANGE_HEADER_INVALID','Unsupported template signing header.') from exc
    key=verifier.keys.get(header.kid)
    require(key is not None and not key.revoked,'EXCHANGE_KEY_UNTRUSTED','Template key is unknown or revoked.')
    raw=decode(second);sig=decode(signature)
    require(len(sig)==64,'EXCHANGE_SIGNATURE_INVALID','Ed25519 signatures are 64 bytes.')
    try:
        key.public_key.verify(sig,(first+'.'+second).encode('ascii'))
    except InvalidSignature as exc:
        raise OptionDomainError('EXCHANGE_SIGNATURE_INVALID','Template signature verification failed.') from exc
    try:
        payload=TemplatePackage.model_validate(strict_json_loads(raw))
    except ValidationError as exc:
        raise OptionDomainError('TEMPLATE_PACKAGE_INVALID','Unsupported template schema or algorithm.') from exc
    require(raw==canonical_bytes(payload.model_dump(mode='json',by_alias=True)),
        'TEMPLATE_PACKAGE_INVALID','Signed template must use canonical JSON.')
    wanted=verifier.audience
    require(payload.iss==key.issuer and (payload.aud,payload.tenant_id,payload.instance_id,payload.environment)==
        (wanted.audience,wanted.tenant_id,wanted.instance_id,wanted.environment),
        'EXCHANGE_AUDIENCE_MISMATCH','Template issuer or installation audience differs.')
    now=verifier.clock()
    require(now.tzinfo is not None,'TIME_INVALID','Verifier clock must be timezone aware.')
    seconds=now.timestamp();skew=verifier.skew_seconds
    require(payload.iat<=seconds+skew and payload.nbf<=seconds+skew and seconds<payload.exp,
        'TEMPLATE_PACKAGE_EXPIRED','Template package is not currently valid.')
    return payload
