"""Private Runner activity scan transport. Callers cannot set native cursors."""

from datetime import timedelta
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .broker_journal import Sequence
from .canonical import utc_datetime
from .errors import require
from .models import ExecutionTarget


class ActivityBackfillRequest(EvidenceModel):
    context: ExecutionTarget
    scan_id: Identifier
    range_start: str
    range_end: str
    page_budget: Annotated[int, Field(ge=1, le=10)]

    @model_validator(mode="after")
    def bounded_window(self):
        start, end = utc_datetime(self.range_start), utc_datetime(self.range_end)
        require(start < end and end - start <= timedelta(days=31), "SOURCE_RANGE_INVALID", "Activity scan requires a bounded window of at most 31 days.")
        return self


class ActivityBackfillProgress(EvidenceModel):
    context: ExecutionTarget
    scan_id: Identifier
    query_hash: Hash
    pages_indexed: Sequence
    records_indexed: Sequence
    pagination_exhausted: bool
    # Acquisition cannot by itself certify financial/lifecycle reconciliation.
    source_complete: Literal[False]
    unresolved_refs: list[Identifier] = Field(min_length=1, max_length=10)


class ActivityInterpretRequest(EvidenceModel):
    context: ExecutionTarget
    limit: Annotated[int, Field(ge=1, le=10)]


class ActivityInterpretProgress(EvidenceModel):
    context: ExecutionTarget
    attempted: Annotated[int, Field(ge=0, le=10)]
    published: Sequence
    non_option: Sequence
    pending: Sequence
    source_complete: Literal[False]
