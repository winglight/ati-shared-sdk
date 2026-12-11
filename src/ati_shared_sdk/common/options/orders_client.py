"""Typed private Orders control client; explicit service token, no write retries."""

from urllib.parse import quote

from pydantic import ValidationError

from .account_evidence import OrdersOwnershipEvidence, account_key
from .broker_journal import JournalSyncRequest, JournalSyncReceipt
from .canonical import utc_datetime
from .errors import OptionDomainError, require
from .models import CommandAccepted, ExecutionTarget, OptionOrderGroupCommand
from .orders_control import WriterLease, WriterLeaseClaim, WriterLeaseRenew
from .protection import ProtectionOrdersEvidence, ProtectionOrdersQuery, ProtectionTerminalRequest, ProtectionTerminalReceipt, ProtectionReplacementRequest, ProtectionReplacementReceipt
from .service_http import OptionServiceHttpClient
from .lifecycle_allocation import LifecycleAllocationRequest, LifecycleAllocationReceipt, LifecycleAllocationQuery, LifecycleAllocationPage


class OptionOrdersClient(OptionServiceHttpClient):
    async def order_identity(self, query):
        from .order_identity import OrderIdentityQuery, OrderIdentityEvidence
        checked = OrderIdentityQuery.model_validate(query.model_dump(mode='json'))
        payload = await self._response('/internal/options/v1/order-groups/identity',checked.context,checked.model_dump(mode='json'))
        try:
            result = OrderIdentityEvidence.model_validate(payload)
            require(result.query == checked,'ORDER_IDENTITY_RESPONSE_INVALID','Orders returned another original group.')
        except (ValidationError,OptionDomainError) as exc:
            raise OptionDomainError('ORDER_IDENTITY_RESPONSE_INVALID','Orders returned invalid broker identity evidence.',status=502) from exc
        return result

    async def close_delivery(self, request):
        return await self._delivery_close_call('/delivery-close', request)

    async def delivery_close_result(self, request):
        return await self._delivery_close_call('/delivery-close-result', request)

    async def _delivery_close_call(self, path, request):
        from .delivery_close import DeliveryCloseRequest, DeliveryCloseReceipt
        checked = DeliveryCloseRequest.model_validate(request.model_dump(mode='json'))
        result = DeliveryCloseReceipt.model_validate(await self._response('/internal/options/v1/lifecycle' + path,
            checked.context, checked.model_dump(mode='json')))
        require(result.request == checked, 'DELIVERY_CLOSE_INVALID', 'Orders returned another delivery exit result.')
        return result

    async def delivery_reduction(self, query):
        from .cash_reduction import CashReductionQuery
        from .delivery_close import DeliveryReductionEvidence
        checked = CashReductionQuery.model_validate(query.model_dump(mode='json'))
        result = DeliveryReductionEvidence.model_validate(await self._response('/internal/options/v1/lifecycle/delivery-reduction',
            checked.context, checked.model_dump(mode='json')))
        require(result.query == checked, 'DELIVERY_CLOSE_INVALID', 'Orders returned another delivery quantity proof.')
        return result

    async def delivery_lots(self, query):
        from .delivery_lots import DeliveryLotQuery, DeliveryLotPage
        checked=DeliveryLotQuery.model_validate(query.model_dump(mode='json'))
        payload=await self._response('/internal/options/v1/lifecycle/delivery-lots',checked.context,checked.model_dump(mode='json'))
        try:
            result=DeliveryLotPage.model_validate(payload)
            require(result.query==checked,'DELIVERY_PAGE_INVALID','Orders returned another delivery scope.')
        except (ValidationError,OptionDomainError) as exc:
            raise OptionDomainError('DELIVERY_PAGE_INVALID','Orders returned a malformed delivery page.',status=502) from exc
        return result

    async def research_snapshot(self, query, *, include_group_history=False):
        from .research_evidence import RESEARCH_GROUP_HISTORY_MEDIA_TYPE, ResearchRoundEvidence
        query = ProtectionOrdersQuery.model_validate(query.model_dump(mode="json"))
        result = ResearchRoundEvidence.model_validate(await self._response(
            "/internal/options/v1/order-groups/research-snapshot", query.context, query.model_dump(mode="json"),
            **({"accept":RESEARCH_GROUP_HISTORY_MEDIA_TYPE} if include_group_history else {})))
        require(result.protection.query == query, "RESEARCH_EVIDENCE_CHANGED", "Orders returned another research round.")
        return result

    async def pending_fees(self, query):
        from .fee_allocation import PendingFeeQuery, PendingFeePage
        query = PendingFeeQuery.model_validate(query.model_dump(mode="json"))
        result = PendingFeePage.model_validate(await self._response("/internal/options/v1/fees/query",
            None, query.model_dump(mode="json")))
        require(result.query == query, "FEE_ALLOCATION_RESPONSE_INVALID", "Orders returned another pending fee query.")
        return result

    async def allocate_fee(self, request):
        from .fee_allocation import FeeAllocationRequest, FeeAllocationReceipt
        request = FeeAllocationRequest.model_validate(request.model_dump(mode="json"))
        result = FeeAllocationReceipt.model_validate(await self._response("/internal/options/v1/fees/allocate",
            None, request.model_dump(mode="json")))
        require(FeeAllocationRequest.model_validate(result.request.model_dump(mode="json")) == request, "FEE_ALLOCATION_RESPONSE_INVALID", "Orders returned another fee attribution.")
        return result

    async def lifecycle_allocations(self, query: LifecycleAllocationQuery) -> LifecycleAllocationPage:
        checked = LifecycleAllocationQuery.model_validate(query.model_dump(mode="json"))
        payload = await self._response("/internal/options/v1/lifecycle/query", checked.context, checked.model_dump(mode="json"))
        try:
            result = LifecycleAllocationPage.model_validate(payload)
            require(result.query == checked, "LIFECYCLE_ALLOCATION_RESPONSE_INVALID", "Orders returned another lifecycle query.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("LIFECYCLE_ALLOCATION_RESPONSE_INVALID", "Orders returned a malformed lifecycle page.", status=502) from exc
        return result

    async def review_lifecycle(self, query):
        from .lifecycle_review import LifecycleReviewQuery, LifecycleReviewEvidence
        checked = LifecycleReviewQuery.model_validate(query.model_dump(mode="json"))
        payload = await self._response("/internal/options/v1/lifecycle/review", checked.context, checked.model_dump(mode="json"))
        try:
            result = LifecycleReviewEvidence.model_validate(payload)
            require(result.query == checked, "LIFECYCLE_REVIEW_INVALID", "Orders returned another lifecycle review.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("LIFECYCLE_REVIEW_INVALID", "Orders returned a malformed lifecycle review.", status=502) from exc
        return result

    async def allocate_lifecycle(self, request: LifecycleAllocationRequest) -> LifecycleAllocationReceipt:
        checked = LifecycleAllocationRequest.model_validate(request.model_dump(mode="json"))
        payload = await self._response("/internal/options/v1/lifecycle/allocate", checked.context,
            checked.model_dump(mode="json"))
        try:
            result = LifecycleAllocationReceipt.model_validate(payload)
            require(result.request == checked, "LIFECYCLE_ALLOCATION_RESPONSE_INVALID", "Orders returned another allocation receipt.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("LIFECYCLE_ALLOCATION_RESPONSE_INVALID", "Orders returned a malformed or mismatched allocation receipt.", status=502) from exc
        return result

    error_prefix = "ORDERS_CONTROL"

    async def exposure_terminal(self, query):
        from .stock_control import StockTerminalQuery, StockTerminalEvidence
        query = StockTerminalQuery.model_validate(query.model_dump(mode="json"))
        result = StockTerminalEvidence.model_validate(await self._response(
            "/internal/exposure/v1/orders/terminal-evidence", query.context, query.model_dump(mode="json")))
        require(result.query == query, "EXPOSURE_TERMINAL_INVALID", "Orders returned another terminal query.")
        return result

    async def exposure_reflection(self, query):
        from .stock_control import StockTerminalQuery, StockReflectionEvidence
        query = StockTerminalQuery.model_validate(query.model_dump(mode="json"))
        result = StockReflectionEvidence.model_validate(await self._response(
            "/internal/exposure/v1/orders/reflection-evidence", query.context, query.model_dump(mode="json")))
        require(result.query == query, "EXPOSURE_TERMINAL_INVALID", "Orders returned another reflection query.")
        return result

    async def cash_reduction(self, query):
        from .cash_reduction import CashReductionQuery, CashReductionEvidence
        query = CashReductionQuery.model_validate(query.model_dump(mode="json"))
        result = CashReductionEvidence.model_validate(await self._response(
            "/internal/exposure/v1/orders/reduction-evidence", query.context, query.model_dump(mode="json")))
        require(result.query == query, "CASH_OWNERSHIP_INVALID", "Orders returned another closing allocation.")
        return result

    async def cash_flat(self, query):
        from .cash_reduction import CashFlatQuery, CashFlatEvidence
        query = CashFlatQuery.model_validate(query.model_dump(mode="json"))
        result = CashFlatEvidence.model_validate(await self._response(
            "/internal/exposure/v1/orders/flat-evidence", query.context, query.model_dump(mode="json")))
        require(result.query == query, "CASH_OWNERSHIP_INVALID", "Orders returned another position's flat proof.")
        return result

    async def admission_readiness(self, target):
        from .admission_activation import OrdersAdmissionEvidence
        target = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        result = OrdersAdmissionEvidence.model_validate(await self._response(
            "/internal/exposure/v1/orders/readiness", target, target.model_dump(mode="json")))
        require(result.context == target, "EXECUTION_TARGET_CHANGED", "Orders returned another account's admission readiness.")
        return result

    async def emergency_close(self, session_id, request):
        from .emergency import OptionEmergencyRequest, OptionEmergencyState
        request = OptionEmergencyRequest.model_validate(request.model_dump(mode="json"))
        result = OptionEmergencyState.model_validate(await self._response(
            "/internal/options/v1/order-groups/protection-leases/" + quote(session_id, safe="") + "/emergency-close",
            request.context, request.model_dump(mode="json"), expected_status=202))
        require(result.request == request and result.lease.protection_session_id == session_id,
                "EMERGENCY_SCOPE_CONFLICT", "Orders accepted another emergency request.")
        return result

    async def emergency_status(self, session_id, target):
        from .emergency import OptionEmergencyState
        wire = await self._response(
            "/internal/options/v1/order-groups/protection-leases/" + quote(session_id, safe="") + "/emergency-status",
            target, {"context": target.model_dump(mode="json")})
        result = OptionEmergencyState.model_validate(wire) if wire is not None else None
        require(result is None or (result.request.context == target and result.lease.protection_session_id == session_id),
                "EMERGENCY_SCOPE_CONFLICT", "Orders returned another emergency scope.")
        return result

    async def recoveries(self, target):
        from .recovery import OptionRecoveryPage
        result = OptionRecoveryPage.model_validate(await self._response(
            "/internal/options/v1/order-groups/protection-recoveries/query", target, {"context": target.model_dump(mode="json")}))
        require(result.context == target and all(item.context == target for item in result.items),
                "RECOVERY_SCOPE_CONFLICT", "Orders returned another recovery scope.")
        return result

    async def activate_recovery(self, request):
        from .recovery import OptionRecovery, OptionRecoveryActivate
        request = OptionRecoveryActivate.model_validate(request.model_dump(mode="json"))
        result = OptionRecovery.model_validate(await self._response(
            "/internal/options/v1/order-groups/protection-recoveries/activate", request.context, request.model_dump(mode="json")))
        require(result.context == request.context and result.recovery_id == request.recovery_id
                and result.close_intent_id == request.close_intent_id and result.phase == "ACTIVE",
                "RECOVERY_SCOPE_CONFLICT", "Orders activated another recovery intent.")
        return result

    async def replace_group(self, group_id, request):
        from .reprice import OptionReplaceRequest
        request = OptionReplaceRequest.model_validate(request.model_dump(mode="json"))
        result = CommandAccepted.model_validate(await self._response(
            "/internal/options/v1/order-groups/" + quote(group_id, safe="") + "/replace",
            request.context, request.model_dump(mode="json"), expected_status=202))
        require((result.command_id, result.resource_id) == (request.command_id, group_id),
                "REPLACEMENT_SCOPE_CONFLICT", "Orders accepted another replacement request.")
        return result

    async def cancel_group(self, group_id, request):
        from .cancel import OptionCancelClient
        return await OptionCancelClient.request_cancel(self, group_id, request)

    async def finish_confirmed_reprice(self, group_id, request, *, abandon=False):
        from .reprice import ConfirmedOpenRepriceResult, OptionReplaceRequest
        request = OptionReplaceRequest.model_validate(request.model_dump(mode="json"))
        operation = "abandon" if abandon else "finish"
        result = ConfirmedOpenRepriceResult.model_validate(await self._response(
            "/internal/options/v1/order-groups/" + quote(group_id, safe="") + "/confirmed-reprice/" + operation,
            request.context, request.model_dump(mode="json")))
        require((result.command_id, result.previous_group_id) == (request.command_id, group_id),
            "REPLACEMENT_SCOPE_CONFLICT", "Orders resolved another price instruction.")
        return result

    async def reconcile_allocations(self, request):
        from .allocation_reconciliation import ProtectionAllocationReceipt
        request = ProtectionTerminalRequest.model_validate(request.model_dump(mode="json"))
        wire = await self._response("/internal/options/v1/order-groups/allocation-reconciliation",
            request.query.context, request.model_dump(mode="json"))
        result = ProtectionAllocationReceipt.model_validate(wire) if wire is not None else None
        require(result is None or result.request == request, "ALLOCATION_SCOPE_CONFLICT", "Orders reconciled another allocation scope.")
        return result

    async def reconcile_replacement(self, request: ProtectionReplacementRequest) -> ProtectionReplacementReceipt:
        request = ProtectionReplacementRequest.model_validate(request.model_dump(mode="json"))
        result = ProtectionReplacementReceipt.model_validate(await self._response(
            "/internal/options/v1/order-groups/replacement-reconciliation", request.query.context, request.model_dump(mode="json")))
        require(result.request.query == request.query and result.request.order_group_id == request.order_group_id,
                "REPLACEMENT_SCOPE_CONFLICT", "Orders reconciled another prior group.")
        return result

    async def reconcile_protection(self, request: ProtectionTerminalRequest) -> ProtectionTerminalReceipt:
        request = ProtectionTerminalRequest.model_validate(request.model_dump(mode="json"))
        result = ProtectionTerminalReceipt.model_validate(await self._response(
            "/internal/options/v1/order-groups/terminal-reconciliation", request.query.context, request.model_dump(mode="json")))
        require(result.request == request, "TERMINAL_SCOPE_CONFLICT", "Orders reconciled another protection session or writer.")
        return result

    async def submit_group(self, command: OptionOrderGroupCommand) -> CommandAccepted:
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        result = CommandAccepted.model_validate(await self._response("/internal/options/v1/order-groups",
            command.order_group.execution_target, command.model_dump(mode="json"), expected_status=202))
        require((result.command_id, result.resource_id) == (command.order_group.command_id, command.order_group.order_group_id),
                "ORDERS_CONTROL_RESPONSE_INVALID", "Orders accepted another command.")
        return result

    async def submit_confirmed_open(self, request) -> CommandAccepted:
        from .confirmed_open import ConfirmedOptionOpen
        request = ConfirmedOptionOpen.model_validate(request.model_dump(mode="json"))
        result = CommandAccepted.model_validate(await self._response("/internal/options/v1/order-groups/confirmed-open",
            request.spec.execution_target, request.model_dump(mode="json"), expected_status=202))
        require((result.command_id, result.resource_id) == (request.order_id, request.order_id+"_open"),
                "ORDERS_CONTROL_RESPONSE_INVALID", "Orders accepted another confirmed limit.")
        return result

    async def retire_expired_unsent(self, command):
        from .cancel import OptionUnsentCancellation
        command=OptionOrderGroupCommand.model_validate(command.model_dump(mode='json'))
        proof=OptionUnsentCancellation.model_validate(await self._response(
            '/internal/options/v1/order-groups/retire-expired-unsent',command.order_group.execution_target,command.model_dump(mode='json')))
        require(proof.original==command and proof.issuer=='risk'
            and utc_datetime(proof.canceled_at)>=utc_datetime(command.expires_at),
            'UNSENT_CANCELLATION_INVALID','Orders must prove the original expired command never sent.')
        return proof

    async def prove_unaccepted_close(self, command):
        from .unaccepted_close import UnacceptedCloseProof
        proof = UnacceptedCloseProof.model_validate(await self._response(
            '/internal/options/v1/order-groups/prove-unaccepted-close',
            command.order_group.execution_target, command.model_dump(mode='json')))
        require(proof.original == command, 'UNACCEPTED_CLOSE_INVALID', 'Orders proved absence for another command.')
        return proof

    async def sync_events(self, target: ExecutionTarget) -> JournalSyncReceipt:
        request = JournalSyncRequest(context=target, limit=100)
        result = JournalSyncReceipt.model_validate(await self._response(
            "/internal/options/v1/order-groups/broker-events/sync", target, request.model_dump(mode="json")))
        require(result.context == target, "EXECUTION_TARGET_CHANGED", "Orders returned another event collection scope.")
        return result

    async def protection_snapshot(self, request: ProtectionOrdersQuery) -> ProtectionOrdersEvidence:
        checked = ProtectionOrdersQuery.model_validate(request.model_dump(mode="json"))
        payload = await self._response("/internal/options/v1/order-groups/protection-snapshot", checked.context,
                                       checked.model_dump(mode="json"))
        try:
            result = ProtectionOrdersEvidence.model_validate(payload)
            require(result.query == checked, "PROTECTION_SCOPE_CONFLICT", "Orders returned another protection scope.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Orders protection evidence is invalid.", status=502) from exc
        return result

    async def _request(self, session_id, target, operation=None, request=None):
        require(type(session_id) is str and 0 < len(session_id) <= 128 and session_id == session_id.strip(),
                "WRITER_REQUEST_INVALID", "A bounded protection session ID is required.")
        path = "/internal/options/v1/order-groups/protection-leases/" + quote(session_id, safe="")
        payload = await self._response(path + "/" + operation if operation else path, target,
            request.model_dump(mode="json") if request is not None else None)
        try:
            from .account_evidence import execution_account_key
            result = WriterLease.model_validate(payload)
            require(execution_account_key(result.execution_target) == execution_account_key(target)
                    and result.protection_session_id == session_id,
                    "EXECUTION_TARGET_CHANGED", "Orders returned another lease scope.")
            if request:
                require(result.guardian_instance_id == request.guardian_instance_id, "WRITER_FENCED", "Orders returned another writer.")
                if operation == "renew":
                    require(result.guardian_epoch == request.guardian_epoch, "WRITER_FENCED", "Orders returned another writer epoch.")
                elif request.expected_epoch is not None:
                    require(result.guardian_epoch in {max(1, request.expected_epoch), request.expected_epoch + 1},
                            "WRITER_FENCED", "Orders returned an unexpected claim epoch.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Orders returned an invalid or mismatched writer lease.", status=502) from exc
        return result

    async def claim_writer(self, session_id: str, request: WriterLeaseClaim) -> WriterLease:
        require(type(request) is WriterLeaseClaim, "WRITER_REQUEST_INVALID", "Expected a typed writer claim.")
        checked = WriterLeaseClaim.model_validate(request.model_dump(mode="json"))
        return await self._request(session_id, checked.context, "claim", checked)

    async def renew_writer(self, session_id: str, request: WriterLeaseRenew) -> WriterLease:
        require(type(request) is WriterLeaseRenew, "WRITER_REQUEST_INVALID", "Expected a typed writer renewal.")
        checked = WriterLeaseRenew.model_validate(request.model_dump(mode="json"))
        return await self._request(session_id, checked.context, "renew", checked)

    async def writer_lease(self, session_id: str, target: ExecutionTarget) -> WriterLease:
        checked = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        return await self._request(session_id, checked)

    async def option_ownership(self, target: ExecutionTarget) -> OrdersOwnershipEvidence:
        checked = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        payload = await self._response("/internal/options/v1/ownership", checked)
        try:
            result = OrdersOwnershipEvidence.model_validate(payload)
            require(result.execution_target == checked, "EXECUTION_TARGET_CHANGED", "Orders returned another ownership scope.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Orders returned invalid ownership evidence.", status=502) from exc
        return result
