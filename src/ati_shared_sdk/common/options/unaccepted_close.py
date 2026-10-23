"""Orders proof of an expired close that never crossed group intake."""
from typing import Literal
from pydantic import model_validator
from .account_evidence import EvidenceModel
from .canonical import utc_datetime
from .errors import require
from .models import OptionOrderGroupCommand


class UnacceptedCloseProof(EvidenceModel):
    kind: Literal['EXPIRED_CLOSE_NOT_ACCEPTED'] = 'EXPIRED_CLOSE_NOT_ACCEPTED'
    original: OptionOrderGroupCommand
    checked_at: str

    @model_validator(mode='after')
    def expired_reduction(self):
        require(self.original.order_group.action != 'OPEN'
            and utc_datetime(self.checked_at) >= utc_datetime(self.original.expires_at),
            'UNACCEPTED_CLOSE_INVALID', 'Only an expired reduction can have permanent intake-absence proof.')
        return self
