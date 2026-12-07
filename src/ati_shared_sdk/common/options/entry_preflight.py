"""Evidence from the final, pre-send check of a direct option opening."""

from typing import Literal

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Identifier
from .canonical import decimal_value, utc_datetime
from .errors import OptionDomainError


class EntryTrigger(EvidenceModel):
    leg_id: Identifier | None = None
    price_side: Literal['BID', 'ASK', 'NET']
    price: str
    threshold: str

    @model_validator(mode='after')
    def check_price(self):
        decimal_value(self.price)
        decimal_value(self.threshold)
        return self


class EntryBook(EvidenceModel):
    leg_id: Identifier
    bid: str
    ask: str
    quote_at: str

    @model_validator(mode='after')
    def check_book(self):
        utc_datetime(self.quote_at)
        decimal_value(self.bid)
        decimal_value(self.ask)
        return self


class EntryPreflightEvidence(EvidenceModel):
    reason: Literal['STOP', 'TAKE_PROFIT', 'DUE_AT', 'SESSION_CLOSED']
    checked_at: str
    session_open_at: str | None = None
    session_close_at: str | None = None
    observed_at: str | None = None
    feed: Identifier | None = None
    quotes: list[EntryBook] = Field(default_factory=list, max_length=100)
    triggers: list[EntryTrigger] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def check_clock(self):
        for value in (self.checked_at, self.session_open_at, self.session_close_at, self.observed_at):
            if value is not None:
                utc_datetime(value)
        return self


class EntryPreflightError(OptionDomainError):
    def __init__(self, code, message, evidence, *, status=422):
        super().__init__(code, message, status=status)
        self.evidence = evidence

    def response(self, correlation_id, *, current_version=None):
        response = super().response(correlation_id, current_version=current_version)
        response['error']['entry_preflight'] = self.evidence.model_dump(mode='json', exclude_none=True)
        return response
