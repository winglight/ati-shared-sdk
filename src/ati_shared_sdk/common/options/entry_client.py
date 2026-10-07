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
