"""Consent-scoped research transport and execution evidence validation."""

from typing import Literal

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_value as D, digest, exact_sum, utc_datetime
from .errors import require
from .ledger import project_cashflows
from .models import IngestExecutionSample, ResearchAck, OptionExecutionSampleDetailsV2


class ResearchConsent(EvidenceModel):
    instance_id: Identifier
    environment: Literal["PAPER", "LIVE"]
    revision: int = Field(ge=1)
    enabled: bool
    scopes: list[Literal["ROUND_FACTS", "FEES", "EXECUTION_QUALITY"]] = Field(max_length=3)
    updated_at: str
    retention_policy: Literal["RETAIN_ACKNOWLEDGED_FACTS"]

    @model_validator(mode="after")
    def valid(self):
        utc_datetime(self.updated_at)
        require(len(set(self.scopes)) == len(self.scopes) and (not self.enabled or "ROUND_FACTS" in self.scopes),
                "RESEARCH_CONSENT_INVALID", "Enabled research consent requires unique scopes including ROUND_FACTS.")
        return self


class ResearchConsentRef(EvidenceModel):
    revision: int = Field(ge=1)
    content_hash: Hash


class ResearchConsentAck(ResearchConsentRef):
    instance_id: Identifier
    environment: Literal["PAPER", "LIVE"]
    status: Literal["ACCEPTED", "DUPLICATE", "CONFLICT"]


class ResearchBatch(EvidenceModel):
    batch_id: Identifier
    events: list[IngestExecutionSample] = Field(min_length=1, max_length=100)
    digest: Hash
    consent_ref: ResearchConsentRef

    @model_validator(mode="after")
    def valid(self):
        require(self.digest == digest({"events": [item.model_dump(mode="json", by_alias=True) for item in self.events],
                    "consent_ref": self.consent_ref.model_dump(mode="json")}),
                "RESEARCH_BATCH_HASH_INVALID", "Research batch differs from its digest.")
        identities = [(item.sample.source_event_id, item.sample.revision) for item in self.events]
        require(len(set(identities)) == len(identities), "RESEARCH_BATCH_INVALID", "Each event revision occurs once per batch.")
        for event in self.events:
            sample, ref = event.sample, event.details.sample_ref
            require((ref.instance_id, ref.source_event_id, ref.revision, ref.content_hash) ==
                    (sample.instance_id, sample.source_event_id, sample.revision, sample.content_hash),
                    "SAMPLE_REFERENCE_MISMATCH", "Each detail record must bind the exact sample revision/hash.")
        return self


class ResearchBatchAck(EvidenceModel):
    batch_id: Identifier
    digest: Hash
    results: list[ResearchAck] = Field(min_length=1, max_length=100)

    def check(self, batch):
        require((self.batch_id, self.digest) == (batch.batch_id, batch.digest)
                and len(self.results) == len(batch.events), "RESEARCH_ACK_MISMATCH", "Peer acknowledged another research batch.")
        for ack, event in zip(self.results, batch.events):
            sample = event.sample
            require((ack.instance_id, ack.source_event_id, ack.revision, ack.content_hash) ==
                    (sample.instance_id, sample.source_event_id, sample.revision, sample.content_hash),
                    "RESEARCH_ACK_MISMATCH", "Peer acknowledged another event revision or hash.")
        return self


def sample_projection(event, selection):
    """Recompute monetary facts from frozen legs and unique actual executions."""
    event = IngestExecutionSample.model_validate(event.model_dump(mode="json", by_alias=True))
    sample, details = event.sample, event.details
    ref = details.sample_ref
    require((ref.instance_id, ref.source_event_id, ref.revision, ref.content_hash) ==
            (sample.instance_id, sample.source_event_id, sample.revision, sample.content_hash),
            "SAMPLE_REFERENCE_MISMATCH", "Details must reference the exact sample revision/hash.")
    require(sample.environment in {"PAPER", "LIVE"} and bool(details.actual_fills),
            "SAMPLE_EVIDENCE_REQUIRED", "Actual samples require executions in an explicit trading environment.")
    legs, actions = {leg.leg_id: leg for leg in selection.legs}, {}
    require(sample.selection_id == selection.selection_id, "SAMPLE_LINEAGE_MISMATCH", "Sample references another selection.")
    for fill in details.actual_fills:
        leg = legs.get(fill.leg_id)
        require(leg is not None and (fill.contract_id, fill.multiplier) == (leg.contract.contract_id, leg.contract.multiplier)
                and fill.source in {"ALPACA", "IBKR"}, "SAMPLE_FILL_MISMATCH", "Fill must match a frozen leg and native broker source.")
        action = "OPEN" if (fill.side == "BUY") == (leg.ratio > 0) else "CLOSE"
        require(actions.setdefault(fill.order_group_id, action) == action,
                "SAMPLE_GROUP_MISMATCH", "An order group cannot mix opening and closing directions.")
    lifecycle = sample.schema_ == 'option.execution-sample/v2'
    require(lifecycle == isinstance(details, OptionExecutionSampleDetailsV2),
            'SAMPLE_VERSION_MISMATCH', 'Sample and details must use the same explicit contract version.')
    if lifecycle:
        from .research_lifecycle import lifecycle_projection, validate_lifecycle_sample
        projection = lifecycle_projection(details, selection, actions)
        validate_lifecycle_sample(sample, projection)
    else:
        projection = project_cashflows(details.actual_fills, details.fee_revisions, group_actions=actions)
    fees = {}
    for fee in details.fee_revisions:
        if fee.fill_id not in fees or fee.revision > fees[fee.fill_id].revision:
            fees[fee.fill_id] = fee
    known_fees = projection.known_fees_cash if lifecycle else exact_sum(D(fee.fee_cash) for fee in fees.values())
    require((D(sample.entry_cashflow), D(sample.exit_cashflow), D(sample.fees_cash)) ==
            (projection.entry_cashflow, projection.exit_cashflow, known_fees),
            "CASHFLOW_MISMATCH", "Sample cash flows or known fees differ from actual execution revisions.")
    require(sample.fees_status == ("FINAL" if projection.fees_final else "PROVISIONAL"),
            "SAMPLE_FEES_MISMATCH", "Missing or provisional fees cannot be reported final.")
    if sample.net_pnl is not None:
        require(projection.net_cashflow is not None and D(sample.net_pnl) == projection.net_cashflow,
                "CASHFLOW_MISMATCH", "Net result requires all fee facts and their exact cash projection.")
    if sample.status == "CLOSED":
        require(not any(projection.quantities.values()), "SAMPLE_NOT_FLAT", "A closed sample must have zero remaining contracts.")
    opening_times = [utc_datetime(fill.effective_at) for fill in details.actual_fills if not fill.is_bust and actions[fill.order_group_id] == "OPEN"]
    require(bool(opening_times) and utc_datetime(sample.opened_at) == min(opening_times),
            "SAMPLE_TIME_MISMATCH", "Opened time must match the first opening execution.")
    require(utc_datetime(sample.opened_at) >= utc_datetime(selection.created_at),
            "SAMPLE_TIME_MISMATCH", "Opening cannot precede the frozen selection.")
    if sample.closed_at:
        require(utc_datetime(sample.closed_at) >= max(utc_datetime(fill.effective_at) for fill in details.actual_fills),
                "SAMPLE_TIME_MISMATCH", "Closure cannot precede an execution included in the sample.")
    return projection
