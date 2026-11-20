"""Read-only option diagnostics and retained preparation receipts."""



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

    async def broker_preview(self,request):
        from .contract import content_hash
        result=await self._response('/internal/options/v1/broker-previews',request.context,request.model_dump(mode='json'))
        require(result.get('context')==request.context.model_dump(mode='json') and result.get('execution_authority') is False
            and result.get('plan_hash')==content_hash('OptionExecutionSpec',request.spec.model_dump(mode='json'))
            and result.get('content_hash')==digest({k:v for k,v in result.items() if k!='content_hash'}),
            'BROKER_PREVIEW_INVALID','Native preview differs from the exact account or plan.')
        return result

    async def activate_account(self, request):
        from .admission_activation import AccountAdmissionReceipt
        body=request.model_dump(mode='json')
        result=AccountAdmissionReceipt.model_validate(await self._response('/internal/exposure/v1/accounts/activate',request.context,body))
        require(result.context==request.context and result.command_id==request.command_id and result.request_hash==digest(body),
            'ADMISSION_RECEIPT_CONFLICT','Risk activated another account or command.')
        return result

    async def account_readiness(self, target):
        from .admission_activation import AccountAdmissionState
        result = AccountAdmissionState.model_validate(await self._response('/internal/exposure/v1/accounts/readiness',target))
        require(result.context == target,'EXECUTION_TARGET_CHANGED','Risk returned readiness for another account.')
        return result

    async def account_limits(self, target):
        from .account_limits import AccountLimitsView
        result = AccountLimitsView.model_validate(await self._response('/internal/exposure/v1/accounts/limits', target))
        require(result.context == target, 'EXECUTION_TARGET_CHANGED', 'Risk returned limits for another execution context.')
        return result

    async def update_account_limits(self, request):
        from .account_limits import AccountLimitsUpdate, AccountLimitsView
        request = AccountLimitsUpdate.model_validate(request.model_dump(mode='json'))
        result = AccountLimitsView.model_validate(await self._response('/internal/exposure/v1/accounts/limits',
            request.context, request.model_dump(mode='json')))
        require(result.context == request.context and result.resource_version == request.expected_version + 1,
            'ACCOUNT_LIMIT_RECEIPT_INVALID', 'Risk returned another limit update receipt.')
        return result

    async def retire_expired_unsent(self, request):
        from .cancel import OptionUnsentCancellation
        request=OptionEntryRequest.model_validate(request.model_dump(mode='json'))
        proof=OptionUnsentCancellation.model_validate(await self._response(
            '/internal/options/v1/entry-preparations/retire-expired-unsent',request.context,request.model_dump(mode='json')))
        group=proof.original.order_group
        require((group.execution_target,group.round_id,group.command_id,group.order_group_id)==
            (request.context,request.round_id,request.command_id,request.order_group_id),
            'UNSENT_CANCELLATION_INVALID','Risk retired another original entry.')
        return proof

    async def evaluate(self, request: OptionEntryRequest):
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        result = OptionEntryDecision.model_validate(await self._response("/internal/options/v1/evaluations",
            request.context, request.model_dump(mode="json")))
        require(result.request_hash == digest(request.model_dump(mode="json")), "CONTENT_HASH_CONFLICT", "Risk evaluated another entry request.")
        return result
