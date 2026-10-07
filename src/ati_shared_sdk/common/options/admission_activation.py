"""Runner evidence for account-wide enforcement of admitted order entry."""

from typing import Literal

from pydantic import model_validator

from .account_evidence import EvidenceModel
from .canonical import utc_datetime
from .errors import require
from .models import ExecutionTarget


class RunnerAdmissionFence(EvidenceModel):
    context: ExecutionTarget
    enforcement_version: Literal[1]
    generation_guard: Literal[True]
    required: bool
    checked_at: str
    valid_until: str

    @model_validator(mode="after")
    def bounded(self):
        duration = (utc_datetime(self.valid_until) - utc_datetime(self.checked_at)).total_seconds()
        require(0 < duration <= 5, "ADMISSION_EVIDENCE_INVALID", "Writer enforcement evidence must be fresh and bounded.")
        return self
