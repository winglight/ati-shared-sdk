"""Read-only broker order identities proven by retained Orders linkage facts."""
from typing import Annotated

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import digest, utc_datetime
from .errors import require
from .order_events import client_order_reference
from .protection import ProtectionOrdersQuery


class OrderIdentityQuery(ProtectionOrdersQuery):
    order_group_id: Identifier


class VerifiedOrderLink(EvidenceModel):
    broker_order_id: Identifier
    broker_session_ref: Hash
    broker_order_ref: Annotated[str, Field(pattern=r'^order_[0-9a-f]{64}$')]
    leg_id: Identifier | None
    receipt_id: Identifier


class OrderIdentityEvidence(EvidenceModel):
    query: OrderIdentityQuery
    client_order_ref: Identifier | None
    links: list[VerifiedOrderLink] = Field(max_length=1000)
    as_of: str
    checkpoint: Hash

    @model_validator(mode='after')
    def verified(self):
        utc_datetime(self.as_of)
        require(self.client_order_ref is None or self.client_order_ref == client_order_reference(self.query.context,self.query.order_group_id),
            'ORDER_IDENTITY_INVALID','Client reference differs from the original group.')
        require(len({item.broker_order_ref for item in self.links}) == len(self.links) and
            len({(item.broker_session_ref,item.broker_order_id) for item in self.links}) == len(self.links),
            'ORDER_IDENTITY_INVALID','Native identities must be unique within their broker session.')
        require(self.checkpoint == digest(self.model_dump(mode='json',exclude={'checkpoint'})),
            'ORDER_IDENTITY_INVALID','Order identity evidence changed.')
        return self
