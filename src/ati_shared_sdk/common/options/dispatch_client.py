"""Independently authenticated dispatch proofs and a non-retrying Runner write."""

from datetime import datetime, timezone
from pydantic import ValidationError

from .errors import OptionDomainError, require
from .guarded_dispatch import DispatchAuthorization, StockDispatchCommand, StockDispatchReceipt
from .service_http import OptionServiceHttpClient


class DispatchAuthorityClient(OptionServiceHttpClient):
    authority: str
    path: str
    error_prefix = "DISPATCH_AUTHORITY"

    def __init__(self, *args, clock=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def authorize(self, request):
        checked = StockDispatchCommand.model_validate(request.model_dump(mode="json"))
        response = await self._response(self.path, checked.context, checked.model_dump(mode="json"))
        try:
            proof = DispatchAuthorization.model_validate(response)
            proof.check(checked, self.authority, self.clock())
            return proof
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("DISPATCH_AUTHORITY_RESPONSE_INVALID", "Dispatch proof is malformed, mismatched or expired.", status=502) from exc


class OrdersDispatchClient(DispatchAuthorityClient):
    authority = "ORDERS"
    path = "/internal/exposure/v1/orders/authorize"

    async def authorize_cash_cancel(self, command):
        from .stock_control import StockControlCommand, StockControlAuthorization
        command = StockControlCommand.model_validate(command.model_dump(mode="json"))
        result = StockControlAuthorization.model_validate(await self._response(
            "/internal/exposure/v1/orders/authorize-cancel", command.context, command.model_dump(mode="json")))
        result.check(command, self.clock())
        return result

    async def authorize_option(self, command):
        from .option_dispatch import OptionDispatchAuthorityClient
        return await OptionDispatchAuthorityClient.authorize_option(self, command)

    async def authorize_cancel(self, command):
        from .cancel import OptionCancelClient
        return await OptionCancelClient.authorize(self, command)


class RiskDispatchClient(DispatchAuthorityClient):
    authority = "RISK"
    path = "/internal/exposure/v1/dispatch/authorize"


class RunnerDispatchClient(OptionServiceHttpClient):
    error_prefix = "RUNNER_DISPATCH"

    async def control(self, command, *, cancel=False):
        from .stock_control import StockControlCommand, StockControlEvidence
        command = StockControlCommand.model_validate(command.model_dump(mode="json"))
        result = StockControlEvidence.model_validate(await self._response(
            "/broker/exposure/v1/stock/control/" + ("cancel" if cancel else "observe"),
            command.context, command.model_dump(mode="json")))
        require(result.command == command, "CASH_ORDER_RESPONSE_INVALID", "Runner returned another control command's evidence.")
        return result

    async def submit(self, request):
        checked = StockDispatchCommand.model_validate(request.model_dump(mode="json"))
        response = await self._response("/broker/exposure/v1/stock", checked.context, checked.model_dump(mode="json"))
        try:
            receipt = StockDispatchReceipt.model_validate(response)
            require(receipt.request_hash == checked.request_hash, "DISPATCH_RECEIPT_INVALID", "Runner returned another order's receipt.")
            require(receipt.adapter_id == {"ALPACA": "alpaca_paper", "IBKR": "ibkr_paper"}[checked.context.broker],
                    "DISPATCH_RECEIPT_INVALID", "Runner returned another adapter's receipt.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("RUNNER_DISPATCH_RESPONSE_INVALID", "Runner returned an invalid dispatch receipt; reconcile before retrying.", status=502) from exc
        return receipt.to_broker()
