"""Supplement original journal facts with adapter-owned identity interpretation."""
from pydantic import model_validator
from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import digest
from .errors import require
from .order_events import NativeExecutionOrigin


class NativeIdentityEvidence(EvidenceModel):
    account_key: Hash
    runner_receipt_id: Identifier
    raw_hash: Hash
    fact_hash: Hash
    identity: NativeExecutionOrigin
    evidence_hash: Hash

    @model_validator(mode="after")
    def exact_proof(self):
        require(bool(self.identity.provider_id and self.identity.order_namespace and self.identity.match_candidate),
                "EXECUTION_ALIAS_INVALID", "Identity evidence needs a complete adapter declaration.")
        require(digest(self.model_dump(mode="json",exclude={"evidence_hash"}))==self.evidence_hash,
                "EXECUTION_ALIAS_INVALID", "Native identity evidence changed.")
        return self
