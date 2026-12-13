"""Typed options read transport; explicit credentials, strict wire, no retries."""

import httpx
from pydantic import ValidationError
from ..discovery import ServiceDiscoveryError
from .errors import BrokerConnectionError

from algo_trader_broker_sdk import dataclass_to_payload, BrokerContractError
from .options import (
    ActivityQuery, ContractPage, OptionActivityPage, OptionCapabilities, OptionConnectionContext,
    OptionContextRequest, OptionContractQuery, OptionHistoryPage, OptionHistoryRequest,
    OptionMarketSnapshot, OptionReconciliation, OptionScope, QualificationBatch,
    QualificationRequest, ReconcileOptionsRequest, SnapshotRequest, option_from_payload,
    OptionAccountPermissions, OptionAccountState,
    OptionCalendar, OptionCalendarQuery, OptionExecutionRequest, OrderPreview,
)
from .options_validation import validate_read_response
from ..options.canonical import canonical_bytes, strict_json_loads
from ..options.errors import OptionDomainError, require


class OptionsReadClientMixin:
    async def current_option_fee_source(self):
        """Current-bound fee profile read; unconfigured is a normal typed state."""
        from ..options.ibkr_fees import IBKROptionFeeSourceResponse
        body = await self._options_http('/fees/current', {})
        try:
            return IBKROptionFeeSourceResponse.model_validate(body)
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError('BROKER_OPTIONS_RESPONSE_INVALID',
                'Invalid current IBKR option fee profile response.', status=502) from exc

    async def estimate_option_fees(self, query):
        """Independent server-owned profile estimate; no caller profile selector."""
        from ..options.ibkr_fees import IBKROptionFeeQuery, IBKROptionFeeEstimateResponse
        query = IBKROptionFeeQuery.model_validate(query)
        body = await self._options_http('/fees/estimate', query.model_dump(mode='json'))
        try:
            result = IBKROptionFeeEstimateResponse.model_validate(body)
            if result.estimate.query != query:
                raise ValueError('Fee estimate changed the exact economic request')
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError('BROKER_OPTIONS_RESPONSE_INVALID',
                'Invalid current-profile option fee estimate response.', status=502) from exc

    async def option_reference_inputs(self, request):
        from ..options.reference_collection import LocalReferenceQuery, LocalReferenceEvidence
        request = LocalReferenceQuery.model_validate(request.model_dump(mode='json'))
        body = await self._options_http('/reference-inputs/read', request.model_dump(mode='json'))
        try:
            result = LocalReferenceEvidence.model_validate(body)
            if result.query != request:
                raise ValueError('Reference response changed the requested context or window')
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError('BROKER_OPTIONS_RESPONSE_INVALID', 'Invalid local reference response.', status=502) from exc

    async def option_flex_coverage(self, request):
        from ..options.flex import FlexCoverageQuery, FlexCoverage
        request = FlexCoverageQuery.model_validate(request.model_dump(mode="json"))
        body = await self._options_http("/lifecycle/flex/coverage", request.model_dump(mode="json"))
        try:
            result = FlexCoverage.model_validate(body)
            if (result.context, result.from_date, result.to_date) != (request.context, request.from_date, request.to_date):
                raise ValueError("Flex coverage changed context or date range")
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Invalid Flex coverage response.", status=502) from exc

    async def import_option_flex_statement(self, request):
        from ..options.flex import FlexStatementImport, FlexStatementReceipt
        request = FlexStatementImport.model_validate(request.model_dump(mode="json"))
        body = await self._options_http("/lifecycle/flex/import", request.model_dump(mode="json"))
        try:
            result = FlexStatementReceipt.model_validate(body)
            if result.context != request.context or result.file_hash != request.file_hash:
                raise ValueError("Flex receipt changed context or file")
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Invalid Flex import receipt.", status=502) from exc

    async def admission_fence(self, target, *, enforce=False):
        from ..options.admission_activation import RunnerAdmissionFence
        from ..options.models import ExecutionTarget
        target = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        body = await self._options_http("/admission/enforce" if enforce else "/admission/status", target.model_dump(mode="json"))
        try:
            result = RunnerAdmissionFence.model_validate(body)
            if result.context != target or (enforce and not result.required):
                raise ValueError("Runner did not enforce the requested account")
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned invalid admission enforcement evidence.", status=502) from exc

    async def bind_option_plan(self, plan):
        from ..options.models import OptionPlanSpec, OptionExecutionSpec
        neutral=OptionPlanSpec.model_validate(plan.model_dump(mode='json') if hasattr(plan,'model_dump') else plan)
        body=await self._options_http('/plans/bind',neutral.model_dump(mode='json'))
        return OptionExecutionSpec.model_validate(body)

    async def bind_option_contracts(self, legs):
        return await self._options_http('/contracts/bind-economic', {'legs':[leg.model_dump(mode='json') for leg in legs]})

    async def current_option_context(self):
        """Read the explicitly established context; never select an account."""
        from ..options.models import ExecutionTarget
        body = await self._options_http("/context/current", {})
        try:
            return ExecutionTarget.model_validate(body)
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned an invalid current context.", status=502) from exc

    async def recover_option_context(self, request):
        from ..options.connection_recovery import OptionConnectionRecovery, OptionConnectionRecoveryReceipt
        request = OptionConnectionRecovery.model_validate(request.model_dump(mode='json'))
        result = OptionConnectionRecoveryReceipt.model_validate(await self._options_http(
            '/context/recovery', request.model_dump(mode='json')))
        if (result.original, result.current) != (request.original, request.current):
            raise OptionDomainError('RECOVERY_CONTEXT_INVALID', 'Runner recovered another account context.')
        return result

    async def option_recovery_context(self, scope):
        from ..options.connection_recovery import OptionConnectionRecoveryReceipt
        from ..options.account_evidence import account_key
        result = await self._options_http('/context/recovery/read', dataclass_to_payload(scope))
        recovery = result.get('recovery')
        if recovery is None:
            return None
        receipt = OptionConnectionRecoveryReceipt.model_validate(recovery)
        target = receipt.original
        if (scope.execution_target, scope.account, scope.profile_id, scope.expected_generation, scope.environment) != (
                account_key(target), target.account_id, target.profile_id, target.expected_generation, target.environment.lower()):
            raise OptionDomainError('RECOVERY_CONTEXT_INVALID', 'Runner returned another recovery scope.')
        return receipt

    async def qualify_cash_stock(self, request):
        from ..options.cash_exposure import CashQualificationRequest, CashInstrumentEvidence
        request = CashQualificationRequest.model_validate(request.model_dump(mode="json"))
        body = await self._options_http("/cash/qualify", request.model_dump(mode="json"))
        try:
            result = CashInstrumentEvidence.model_validate(body)
            if (result.context, result.symbol, result.currency, result.asset_class) != (
                    request.context, request.symbol, request.currency, "US_EQUITY"):
                raise ValueError("Qualification differs from the requested stock")
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned an invalid cash qualification.", status=502) from exc

    async def cancel_option_group(self, command, *, recover=False):
        from ..options.cancel import OptionCancelClient
        client = await self._ensure_client()
        return await OptionCancelClient(str(client.base_url), service_token=self._options_service_token,
            client=client, timeout=self._timeout).dispatch(command, recover=recover)

    async def submit_option_group(self, command, *, recover=False):
        from ..options.option_dispatch import OptionRunnerDispatchClient
        client = await self._ensure_client()
        remote = OptionRunnerDispatchClient(str(client.base_url), service_token=self._options_service_token,
            client=client, timeout=self._timeout)
        return await remote.submit(command, recover=recover)

    async def control_admitted_stock(self, command, *, cancel=False):
        from ..options.dispatch_client import RunnerDispatchClient
        client = await self._ensure_client()
        return await RunnerDispatchClient(str(client.base_url), service_token=self._options_service_token,
            client=client, timeout=self._timeout).control(command, cancel=cancel)

    async def retained_trade_callbacks(self, after: int, limit: int = 100):
        from .trade_callbacks import TradeCallbackPage

        require(bool(self._options_service_token), "SERVICE_AUTH_UNCONFIGURED", "Orders service authorization is required.")
        require(type(after) is int and after >= 0 and type(limit) is int and 1 <= limit <= 100,
                "CALLBACK_CURSOR_INVALID", "Invalid retained callback page request.")
        client = await self._ensure_client()
        response = await client.get("/broker/exposure/v1/trade-callbacks", params={"after": after, "limit": limit},
            headers={"Authorization": "Bearer " + self._options_service_token}, follow_redirects=False)
        page = TradeCallbackPage.model_validate(self._handle_response(response))
        require(page.after == after and len(page.items) <= limit, "CALLBACK_CURSOR_INVALID", "Retained callback page changed scope.")
        return page

    async def retained_trade_callbacks_for_client(self, adapter_id, client_reference):
        from algo_trader_broker_sdk.serialization import trade_update_from_payload
        from .trade_callbacks import RetainedTradeCallback

        require(bool(self._options_service_token), "SERVICE_AUTH_UNCONFIGURED", "Orders service authorization is required.")
        client = await self._ensure_client()
        response = await client.get("/broker/exposure/v1/trade-callbacks/by-client",
            params={"adapter_id": adapter_id, "client_reference": client_reference},
            headers={"Authorization": "Bearer " + self._options_service_token}, follow_redirects=False)
        result = self._handle_response(response)["items"]
        require(isinstance(result, list) and len(result) <= 256, "CALLBACK_RESULT_INVALID", "Invalid callback scope result.")
        callbacks = [trade_update_from_payload(RetainedTradeCallback.model_validate(item).payload()) for item in result]
        require(all(item.adapter_id == adapter_id and item.client_order_id == client_reference for item in callbacks),
                "CALLBACK_RESULT_INVALID", "Callback result changed its requested identity.")
        return callbacks

    async def place_guarded_stock_order(self, request):
        from ..options.dispatch_client import RunnerDispatchClient
        client = await self._ensure_client()
        remote = RunnerDispatchClient(str(client.base_url), service_token=self._options_service_token,
                                      client=client, timeout=self._timeout)
        return await remote.submit(request)

    async def _options_http(self, path, payload, *, expected_status=200):
        token = self._options_service_token
        if not token:
            raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "An explicit options service credential is required.", status=503)
        try:
            client = await self._ensure_client()
            response = await client.post("/broker/options/v1" + path, content=canonical_bytes(payload),
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"}, timeout=self._timeout)
        except (httpx.TransportError, ServiceDiscoveryError, BrokerConnectionError) as exc:
            # Only fixed read endpoints receive transport-stage diagnostics. Do not
            # expose exception text/URLs, infer DNS failures, or retry requests.
            read_paths = {"/history", "/underlying/history", "/snapshots", "/calendar", "/capabilities"}
            message = "Options read transport is unavailable."
            if path in read_paths:
                kind = next((label for error_type, label in (
                    (httpx.ConnectTimeout, "CONNECT_TIMEOUT"),
                    (httpx.ReadTimeout, "READ_TIMEOUT"),
                    (httpx.WriteTimeout, "WRITE_TIMEOUT"),
                    (httpx.PoolTimeout, "POOL_TIMEOUT"),
                    (httpx.ConnectError, "CONNECT_ERROR"),
                    (httpx.ReadError, "READ_ERROR"),
                    (httpx.WriteError, "WRITE_ERROR"),
                    (httpx.RemoteProtocolError, "REMOTE_PROTOCOL_ERROR"),
                ) if isinstance(exc, error_type)), "TRANSPORT_ERROR")
                message = f"Options read transport is unavailable ({kind})."
            raise OptionDomainError("BROKER_OPTIONS_TRANSPORT_UNAVAILABLE", message, status=503,
                next_action="Check Runner connectivity and matching service diagnostics. No request was retried; verify any state-changing outcome before retrying.") from exc
        try:
            body = strict_json_loads(response.content)
        except OptionDomainError as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner did not return strict options JSON.", status=502) from exc
        if response.status_code >= 400:
            error = body.get("error") if isinstance(body, dict) else None
            if not isinstance(error, dict) or not isinstance(error.get("code"), str) or not isinstance(error.get("message"), str):
                raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned an invalid options error envelope.", status=502)
            raise OptionDomainError(error["code"], error["message"], status=response.status_code,
                next_action=error.get("next_action") if isinstance(error.get("next_action"), str) else None)
        if response.status_code != expected_status:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Unexpected options read response status.", status=502)
        return body

    async def _options_read(self, path, request, request_type, response_type):
        token = self._options_service_token
        if not token:
            raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "An explicit options service credential is required.", status=503)
        # Revalidate even DTO instances supplied by callers; never coerce old dictionaries.
        if type(request) is not request_type:
            raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "Expected the operation's typed options request.")
        try:
            payload = dataclass_to_payload(option_from_payload(request_type, dataclass_to_payload(request)))
        except BrokerContractError as exc:
            raise OptionDomainError("OPTIONS_CONTRACT_INVALID", str(exc)) from exc
        body = await self._options_http(path, payload)
        if response_type is None:
            if body != {"scope": payload, "verified": True}:
                raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner did not verify the requested context.", status=502)
            return None
        try:
            result = option_from_payload(response_type, body)
            validate_read_response(request, result)
        except (BrokerContractError, ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned an invalid options response.", status=502) from exc
        return result

    async def establish_option_context(self, request: OptionContextRequest) -> OptionConnectionContext:
        return await self._options_read("/context", request, OptionContextRequest, OptionConnectionContext)

    async def guard_option_context(self, request: OptionScope) -> None:
        await self._options_read("/guard", request, OptionScope, None)

    async def option_capabilities(self, request: OptionScope) -> OptionCapabilities:
        return await self._options_read("/capabilities", request, OptionScope, OptionCapabilities)

    async def option_account_permissions(self, request: OptionScope) -> OptionAccountPermissions:
        return await self._options_read("/account/permissions", request, OptionScope, OptionAccountPermissions)

    async def option_account_state(self, request: OptionScope) -> OptionAccountState:
        return await self._options_read("/account/state", request, OptionScope, OptionAccountState)

    async def option_account_display(self, request: OptionScope) -> dict:
        return await self._options_http('/account/display', dataclass_to_payload(request))

    async def list_option_contracts(self, request: OptionContractQuery) -> ContractPage:
        return await self._options_read("/contracts/query", request, OptionContractQuery, ContractPage)

    async def qualify_option_contracts(self, request: QualificationRequest) -> QualificationBatch:
        return await self._options_read("/contracts/qualify", request, QualificationRequest, QualificationBatch)

    async def option_snapshot(self, request: SnapshotRequest) -> OptionMarketSnapshot:
        return await self._options_read("/snapshots", request, SnapshotRequest, OptionMarketSnapshot)

    async def stream_option_quotes(self, request):
        from .option_stream_client import open_quotes
        return await open_quotes(self, request)

    async def option_history(self, request: OptionHistoryRequest) -> OptionHistoryPage:
        return await self._options_read("/history", request, OptionHistoryRequest, OptionHistoryPage)

    async def underlying_snapshot(self, request):
        from ..options.underlying_client import snapshot, RunnerTransport
        return await snapshot(RunnerTransport(self), request)

    async def underlying_research_reference(self, request):
        from ..options.underlying_client import research_reference, RunnerTransport
        return await research_reference(RunnerTransport(self), request)

    async def underlying_history(self, request):
        from ..options.underlying_client import history, RunnerTransport
        return await history(RunnerTransport(self), request)

    async def option_calendar(self, request: OptionCalendarQuery) -> OptionCalendar:
        return await self._options_read("/calendar", request, OptionCalendarQuery, OptionCalendar)

    async def reconcile_options(self, request: ReconcileOptionsRequest) -> OptionReconciliation:
        return await self._options_read("/reconciliation", request, ReconcileOptionsRequest, OptionReconciliation)

    async def preview_option_order(self, request: OptionExecutionRequest) -> OrderPreview:
        return await self._options_read("/orders/preview", request, OptionExecutionRequest, OrderPreview)

    async def option_lifecycle_events(self, request: ActivityQuery) -> OptionActivityPage:
        return await self._options_read("/lifecycle/query", request, ActivityQuery, OptionActivityPage)

    async def option_journal_events(self, request):
        from ..options.broker_journal import JournalPage, JournalQuery
        if type(request) is not JournalQuery:
            raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "Expected a typed journal query.")
        request = JournalQuery.model_validate(request.model_dump(mode="json"))
        body = await self._options_http("/events/query", request.model_dump(mode="json"))
        try:
            page = JournalPage.model_validate(body)
            if page.context != request.context or page.after_sequence != request.after_sequence or len(page.events) > request.limit:
                raise ValueError("Journal page changed the requested scope, cursor or limit")
            return page
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned an invalid journal page.", status=502) from exc

    async def backfill_option_activities(self, request):
        from ..options.activity_backfill import ActivityBackfillRequest, ActivityBackfillProgress
        if type(request) is not ActivityBackfillRequest:
            raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "Expected a typed activity backfill request.")
        request = ActivityBackfillRequest.model_validate(request.model_dump(mode="json"))
        body = await self._options_http("/activities/backfill", request.model_dump(mode="json"))
        try:
            result = ActivityBackfillProgress.model_validate(body)
            if result.context != request.context or result.scan_id != request.scan_id:
                raise ValueError("Activity progress changed its requested scope or scan")
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned invalid activity progress.", status=502) from exc

    async def interpret_option_activities(self, request):
        from ..options.activity_backfill import ActivityInterpretRequest, ActivityInterpretProgress
        if type(request) is not ActivityInterpretRequest:
            raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "Expected typed activity interpretation request.")
        request = ActivityInterpretRequest.model_validate(request.model_dump(mode="json"))
        body = await self._options_http("/activities/interpret", request.model_dump(mode="json"))
        try:
            result = ActivityInterpretProgress.model_validate(body)
            if result.context != request.context or result.attempted > request.limit:
                raise ValueError("Activity interpretation changed scope or limit")
            return result
        except (ValidationError, OptionDomainError, ValueError) as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Runner returned invalid interpretation progress.", status=502) from exc

