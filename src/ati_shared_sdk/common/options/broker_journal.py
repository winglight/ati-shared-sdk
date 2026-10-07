"""Private durable Runner feed; delivery progress is not broker completeness."""

from base64 import b64decode
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, account_key
from .canonical import digest, utc_datetime
from .errors import require
from .models import ExecutionTarget
from .order_events import BrokerFact

Sequence = Annotated[int, Field(ge=0, le=2**53 - 1)]


class JournalQuery(EvidenceModel):
    context: ExecutionTarget
    after_sequence: Sequence
    limit: Annotated[int, Field(ge=1, le=100)]


class JournalSyncRequest(EvidenceModel):
    context: ExecutionTarget
    limit: Annotated[int, Field(ge=1, le=100)]


class JournalSyncReceipt(EvidenceModel):
    context: ExecutionTarget
    consumed_sequence: Sequence
    observed_runner_head: Sequence
    has_more: bool
    replayed_receipts: Sequence
    unresolved_receipts: Sequence
    replay_sequence: Sequence


class RawBrokerReceipt(EvidenceModel):
    receipt_id: Identifier
    source: Identifier
    native_event_id: Identifier | None
    observed_target: ExecutionTarget
    raw_payload_base64: str = Field(min_length=1, max_length=11184812)
    raw_hash: Hash

    @model_validator(mode="after")
    def raw_integrity(self):
        try:
            raw = b64decode(self.raw_payload_base64, validate=True)
        except ValueError as exc:
            raise ValueError("Raw evidence is not strict base64") from exc
        require(0 < len(raw) <= 8 * 1024 * 1024 and sha256(raw).hexdigest() == self.raw_hash,
                "RAW_AUTHORITY_CONFLICT", "Raw broker bytes do not match their digest.")
        return self


class SourceWatermark(EvidenceModel):
    source: Identifier
    dataset: Literal["ORDERS", "EXECUTIONS", "FEES", "POSITIONS", "LIFECYCLE", "ORDER_STREAM"]
    source_ref: Identifier
    query_hash: Hash
    range_start: str
    range_end: str
    cursor: Identifier | None
    source_complete: bool
    unresolved_refs: list[Identifier] = Field(max_length=1000)
    reconciled_at: str

    @model_validator(mode="after")
    def bounded_evidence(self):
        require(utc_datetime(self.range_start) <= utc_datetime(self.range_end) <= utc_datetime(self.reconciled_at),
                "SOURCE_RANGE_INVALID", "Source evidence requires an observed bounded range.")
        require(not self.source_complete or (self.cursor is None and not self.unresolved_refs),
                "SOURCE_INCOMPLETE", "A paginated or unresolved source cannot claim completeness.")
        return self


class JournalEventBase(EvidenceModel):
    event_id: Hash
    sequence: Annotated[int, Field(ge=1, le=2**53 - 1)]
    created_at: str

    @field_validator("created_at")
    @classmethod
    def utc_time(cls, value):
        utc_datetime(value)
        return value


class RawJournalEvent(JournalEventBase):
    kind: Literal["RAW"]
    raw: RawBrokerReceipt


class NormalizedJournalEvent(JournalEventBase):
    kind: Literal["NORMALIZED"]
    receipt_id: Identifier
    raw_hash: Hash
    fact: BrokerFact


class WatermarkJournalEvent(JournalEventBase):
    kind: Literal["WATERMARK"]
    watermark: SourceWatermark
    captured_through_sequence: Sequence


JournalEvent = Annotated[RawJournalEvent | NormalizedJournalEvent | WatermarkJournalEvent, Field(discriminator="kind")]
JOURNAL_EVENT = TypeAdapter(JournalEvent)


def journal_event_id(target, wire):
    return digest([account_key(target), {key: value for key, value in wire.items() if key != "event_id"}])


class JournalPage(EvidenceModel):
    context: ExecutionTarget
    after_sequence: Sequence
    head_sequence: Sequence
    next_sequence: Sequence
    has_more: bool
    events: list[JournalEvent] = Field(max_length=100)

    @model_validator(mode="after")
    def contiguous_page(self):
        require(self.after_sequence <= self.next_sequence <= self.head_sequence,
                "JOURNAL_CURSOR_INVALID", "Journal page cursor is outside the durable stream.")
        require(self.next_sequence - self.after_sequence == len(self.events) and
                all(event.sequence == self.after_sequence + index + 1 for index, event in enumerate(self.events)),
                "JOURNAL_GAP", "Journal delivery must be contiguous.")
        require(self.has_more == (self.next_sequence < self.head_sequence) and (bool(self.events) or not self.has_more),
                "JOURNAL_GAP", "An empty page cannot skip retained events.")
        for event in self.events:
            require(event.event_id == journal_event_id(self.context, event.model_dump(mode="json")),
                    "JOURNAL_INTEGRITY_CONFLICT", "Journal event contents changed.")
            if event.kind == "RAW":
                require(account_key(event.raw.observed_target) == account_key(self.context),
                        "EXECUTION_TARGET_CHANGED", "Raw receipt belongs to another stable account.")
            if event.kind == "WATERMARK":
                require(event.captured_through_sequence < event.sequence,
                        "JOURNAL_CURSOR_INVALID", "Watermark cannot prove future receipts.")
        return self
