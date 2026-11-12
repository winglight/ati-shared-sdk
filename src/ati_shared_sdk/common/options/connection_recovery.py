"""A current native connection for reads and reductions of a frozen PAPER scope."""
from typing import Literal
from pydantic import model_validator, field_validator
from .account_evidence import EvidenceModel, Hash
from .models import ExecutionTarget
from .errors import require


def check_recovery_targets(original, current):
    require(original.broker == current.broker and original.broker in {'ALPACA','IBKR'}
        and original.environment == current.environment == 'PAPER'
        and (original.account_id, original.profile_id) == (current.account_id, current.profile_id)
        and original.expected_generation < current.expected_generation,
        'RECOVERY_CONTEXT_INVALID', 'Recovery requires a newer connection of the same supported PAPER account and profile.')


class OptionConnectionRecovery(EvidenceModel):
    original: ExecutionTarget
    current: ExecutionTarget

    @model_validator(mode='after')
    def scope(self):
        check_recovery_targets(self.original, self.current)
        return self


class OptionConnectionRecoveryReceipt(OptionConnectionRecovery):
    connection_id: Hash
    registered_at: str
    reduce_only: Literal[True] = True

    @field_validator('registered_at')
    @classmethod
    def valid_time(cls, value):
        from .canonical import utc_datetime
        utc_datetime(value)
        return value
