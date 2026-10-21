"""Plain JSON research definitions delivered through the authenticated account."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from pydantic import model_serializer, field_validator
from .account_evidence import EvidenceModel, Identifier
from .errors import require
from .models import SelectionBundlePayload

class SelectionDelivery(EvidenceModel):
    transport_version: Literal['2.0'] = '2.0'
    content_type: Literal['application/ati-options+json'] = 'application/ati-options+json'
    payload: SelectionBundlePayload
    request_id: Identifier

    @field_validator('payload', mode='before')
    @classmethod
    def definition_fields(cls, value):
        return value.model_dump(mode='json', by_alias=True) if hasattr(value, 'model_dump') else value

    @model_serializer
    def json_definition(self):
        return dict(transport_version=self.transport_version, content_type=self.content_type,
            payload=self.payload.model_dump(mode='json', by_alias=True), request_id=self.request_id)

@dataclass(frozen=True)
class ExchangeAudience:
    tenant_id: str
    instance_id: str
    environment: str
    audience: str

    def __post_init__(self):
        require(all(type(value) is str and value for value in (self.tenant_id, self.instance_id, self.audience))
                and self.environment in {'PAPER', 'LIVE'}, 'EXCHANGE_SCOPE_UNCONFIGURED',
                'An explicit account delivery scope is required.')

class SelectionDeliveryReader:
    def __init__(self, audience: ExchangeAudience, *, clock=None):
        self.audience = audience
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def read(self, delivery):
        payload = SelectionDelivery.model_validate(delivery.model_dump(mode='json', by_alias=True)).payload
        wanted = self.audience
        require((payload.aud, payload.tenant_id, payload.instance_id, payload.environment) ==
                (wanted.audience, wanted.tenant_id, wanted.instance_id, wanted.environment),
                'EXCHANGE_AUDIENCE_MISMATCH', 'Definition belongs to another account delivery scope.')
        now = self.clock()
        require(now.tzinfo is not None, 'TIME_INVALID', 'Delivery clock must be timezone aware.')
        require(payload.iat <= now.timestamp() and payload.nbf <= now.timestamp() < payload.exp,
                'BUNDLE_EXPIRED', 'Definition is not currently valid.')
        return payload
