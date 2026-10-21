"""Plain JSON declarative template definitions; publication never grants execution."""
from datetime import datetime, timezone
from typing import Annotated, Literal
from pydantic import Field, model_validator, model_serializer, field_validator
from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import digest
from .errors import require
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

class TemplateDelivery(EvidenceModel):
    content_type: Literal['application/ati-option-template+json'] = 'application/ati-option-template+json'
    transport_version: Literal['2.0'] = '2.0'
    payload: TemplatePackage

    @field_validator('payload', mode='before')
    @classmethod
    def definition_fields(cls, value):
        return value.model_dump(mode='json', by_alias=True) if hasattr(value, 'model_dump') else value

    @model_serializer
    def json_definition(self):
        return dict(transport_version=self.transport_version, content_type=self.content_type,
            payload=self.payload.model_dump(mode='json', by_alias=True))


def create_template_delivery(payload):
    return TemplateDelivery(payload=TemplatePackage.model_validate(payload.model_dump(mode='json', by_alias=True)))


def read_template_package(delivery, reader=None):
    payload = TemplateDelivery.model_validate(delivery.model_dump(mode='json', by_alias=True)).payload
    if reader is not None:
        wanted = reader.audience
        require((payload.aud, payload.tenant_id, payload.instance_id, payload.environment) ==
            (wanted.audience, wanted.tenant_id, wanted.instance_id, wanted.environment),
            'EXCHANGE_AUDIENCE_MISMATCH', 'Template belongs to another account delivery scope.')
    now = reader.clock() if reader is not None else datetime.now(timezone.utc)
    require(now.tzinfo is not None, 'TIME_INVALID', 'Delivery clock must be timezone aware.')
    require(payload.iat <= now.timestamp() and payload.nbf <= now.timestamp() < payload.exp,
        'TEMPLATE_PACKAGE_EXPIRED', 'Template definition is not currently valid.')
    return payload
