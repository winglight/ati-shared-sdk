"""Retained stock BBO observations: research evidence, never current authority."""
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, account_key
from .canonical import digest, utc_datetime
from .errors import require
from .underlying_market import UnderlyingScope, UnderlyingSnapshot, current_underlying_quote


class UnderlyingResearchQuery(UnderlyingScope):
    purpose: Literal['RESEARCH'] = 'RESEARCH'


def complete_reference(quote):
    """No last/bar substitute, unknown feed, or receipt-only frozen source."""
    return (quote.bid is not None and quote.ask is not None
        and Decimal('0') < Decimal(quote.bid) <= Decimal(quote.ask)
        and quote.bid_size is not None and quote.ask_size is not None
        and min(Decimal(quote.bid_size), Decimal(quote.ask_size)) > 0
        and not any(s in quote.feed.upper() for s in ('UNKNOWN', 'DENIED', 'UNAVAILABLE'))
        and (current_underlying_quote(quote) or quote.price_quality in {'FROZEN', 'DELAYED'}
            and quote.quote_time_basis == 'PROVIDER_QUOTE'))


class UnderlyingResearchReference(EvidenceModel):
    query: UnderlyingResearchQuery
    observation: UnderlyingSnapshot
    source_kind: Literal['NATIVE_SNAPSHOT', 'HISTORICAL_BID_ASK']
    observation_hash: Hash
    read_at: str
    observation_age_ms: int = Field(ge=0)
    quote_basis: Literal['LAST_KNOWN_RESEARCH_OBSERVATION'] = 'LAST_KNOWN_RESEARCH_OBSERVATION'
    execution_authority: Literal[False] = False

    @classmethod
    def from_observation(cls, query, observation, source_kind, read_at):
        return cls(query=query, observation=observation, source_kind=source_kind, read_at=read_at,
            observation_hash=digest(observation.model_dump(mode='json')),
            observation_age_ms=int((utc_datetime(read_at)-utc_datetime(observation.as_of)).total_seconds()*1000))

    @model_validator(mode='after')
    def verify(self):
        q, old = self.query, self.observation
        require(account_key(q.context) == account_key(old.context)
            and q.context.profile_id == old.context.profile_id and q.underlying == old.underlying
            and old.context.expected_generation <= q.context.expected_generation,
            'UNDERLYING_REFERENCE_SCOPE_MISMATCH', 'Reference must preserve the original source context in the same account and profile.')
        require(complete_reference(old), 'UNDERLYING_QUOTE_MISSING', 'Reference needs a genuine complete paired stock BBO and its original source clock.')
        require(self.source_kind != 'HISTORICAL_BID_ASK' or
            old.context.broker == 'IBKR' and old.feed == 'IBKR_HISTORICAL_BID_ASK'
            and old.quote_time_basis == 'PROVIDER_QUOTE' and old.price_quality == 'FROZEN',
            'UNDERLYING_REFERENCE_SOURCE_INVALID', 'Historical reference must preserve its native BID_ASK source.')
        require(self.observation_hash == digest(old.model_dump(mode='json')),
            'CONTENT_HASH_CONFLICT', 'Retained stock observation changed.')
        require(utc_datetime(old.observed_at) <= utc_datetime(self.read_at),
            'UNDERLYING_DATA_INVALID', 'Reference read precedes the retained observation.')
        require(self.observation_age_ms == int((utc_datetime(self.read_at)-utc_datetime(old.as_of)).total_seconds()*1000),
            'UNDERLYING_DATA_INVALID', 'Reference age differs from its original source clock.')
        return self
