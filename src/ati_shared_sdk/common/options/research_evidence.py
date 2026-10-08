"""Private, bounded Orders evidence for Local research publication."""

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash
from .canonical import digest
from .errors import require
from .models import FeeRevision, Fill
from .protection import ProtectionOrdersEvidence


class ResearchRoundEvidence(EvidenceModel):
    protection: ProtectionOrdersEvidence
    fills: list[Fill] = Field(max_length=10000)
    fee_revisions: list[FeeRevision] = Field(max_length=10000)
    checkpoint: Hash

    @model_validator(mode="after")
    def valid(self):
        body = self.model_dump(mode="json", exclude={"checkpoint"})
        require(self.checkpoint == digest(body), "RESEARCH_EVIDENCE_CHANGED", "Research evidence differs from its checkpoint.")
        groups = {item.order_group.order_group_id: item.order_group for item in self.protection.groups}
        identities = set()
        for fill in self.fills:
            group = groups.get(fill.order_group_id)
            leg = next((item for item in group.legs if item.leg_id == fill.leg_id), None) if group else None
            require(leg is not None and (fill.contract_id, fill.side) == (leg.contract_id, leg.side),
                    "RESEARCH_FILL_SCOPE_CHANGED", "Research execution differs from its retained group and leg.")
            require(fill.fill_id not in identities, "RESEARCH_FILL_SCOPE_CHANGED", "Return one current revision per execution.")
            identities.add(fill.fill_id)
        require(all(fee.fill_id in identities for fee in self.fee_revisions)
                and len({fee.fill_id for fee in self.fee_revisions}) == len(self.fee_revisions),
                "RESEARCH_FEE_SCOPE_CHANGED", "Return one current fee revision per known execution.")
        return self
