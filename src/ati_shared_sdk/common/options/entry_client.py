"""Options-to-Risk evaluation and atomic reservation/preparation client."""

from .account_evidence import EvidenceModel, Hash
from .canonical import digest
from .entry_risk import OptionEntryDecision, OptionEntryRequest
from .errors import require
from .models import Reservation
from .protection import ProtectionDetails
from .service_http import OptionServiceHttpClient


class OptionEntryPrepared(EvidenceModel):
    request_hash: Hash
    reservation: Reservation
    protection: ProtectionDetails

    def check(self, request):
        authority = self.protection.entry_authorization
        require(self.request_hash == digest(request.model_dump(mode="json")) and authority is not None
                and authority.risk_evidence is not None and authority.risk_evidence.request == request
                and self.protection.reservation_id == self.reservation.reservation_id
                and self.reservation.execution_target == request.context and self.reservation.owner_id == request.round_id
                and self.reservation.command_id == request.command_id and self.reservation.claim_hash == authority.claim_hash
                and self.reservation.account_checkpoint == authority.risk_evidence.account.checkpoint
                and self.reservation.held_bp_cash == authority.risk_evidence.metrics.required_buying_power
                and self.reservation.held_risk_cash == authority.risk_evidence.metrics.incremental_max_loss_cash
                and self.reservation.status == "HELD" and self.protection.session.status == "PREPARED",
                "ENTRY_PREPARATION_INVALID", "Risk preparation differs from the requested frozen entry.")
        return self


class OptionEntryClient(OptionServiceHttpClient):
    error_prefix = "OPTION_ENTRY"

    async def replace(self, request):
        from .reprice import OptionEntryReplacementRequest, opening_terms
        request = OptionEntryReplacementRequest.model_validate(request.model_dump(mode="json"))
        result = OptionEntryPrepared.model_validate(await self._response("/internal/options/v1/entry-replacements",
            request.context, request.model_dump(mode="json")))
        details, reservation = result.protection, result.reservation
        authority, proof = details.entry_authorization, details.replacement_receipt
        require(result.request_hash == digest(request.model_dump(mode="json")) and authority is not None
                and authority.risk_evidence is not None and proof is not None
                and details.session.protection_session_id == request.protection_session_id
                and proof.request.order_group_id == request.previous_group_id
                and authority.command.order_group.command_id == request.command_id
                and details.reservation_id == reservation.reservation_id
                and reservation.execution_target == request.context and reservation.command_id == request.command_id
                and reservation.status == "COMMITTED" and reservation.claim_hash == authority.claim_hash
                and reservation.bound_order_group_id == authority.command.order_group.order_group_id
                and reservation.account_checkpoint == authority.risk_evidence.account.checkpoint
                and reservation.held_bp_cash == authority.risk_evidence.metrics.required_buying_power
                and reservation.held_risk_cash == authority.risk_evidence.metrics.incremental_max_loss_cash,
                "ENTRY_REPLACEMENT_INVALID", "Risk returned another replacement or reservation.")
        terms = authority.risk_evidence.request.replacement
        require(terms is not None and terms == opening_terms(details.spec, proof, prior_fee_bound_cash=terms.prior_fee_bound_cash),
                "ENTRY_REPLACEMENT_INVALID", "Replacement terms differ from the terminal proof.")
        return result

    async def evaluate(self, request: OptionEntryRequest):
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        result = OptionEntryDecision.model_validate(await self._response("/internal/options/v1/evaluations",
            request.context, request.model_dump(mode="json")))
        require(result.request_hash == digest(request.model_dump(mode="json")), "CONTENT_HASH_CONFLICT", "Risk evaluated another entry request.")
        return result

    async def prepare(self, request: OptionEntryRequest):
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        result = OptionEntryPrepared.model_validate(await self._response("/internal/options/v1/reservations",
            request.context, request.model_dump(mode="json")))
        return result.check(request)
