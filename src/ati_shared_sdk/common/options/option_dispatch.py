"""Authenticated option dispatch approval and exact native receipts."""

from datetime import datetime, timezone

from algo_trader_broker_sdk.options import OptionOrderState, option_from_payload
from pydantic import model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import utc_datetime
from .schedule import within_entry_window
from .errors import require
from .market import OptionMarketEvidence
from .models import OptionExecutionSpec, OptionOrderGroupCommand
from .order_events import client_order_reference
from .semantics import validate_command_for_spec
from .service_http import OptionServiceHttpClient


class OptionDispatchApproval(EvidenceModel):
    command_hash: Hash
    guardian_instance_id: Identifier
    spec: OptionExecutionSpec
    market: OptionMarketEvidence | None
    checked_at: str
    valid_until: str

    def needs_native_quote_check(self, command):
        return (command.order_group.action != "OPEN" and self.market is not None
                and utc_datetime(self.valid_until) > utc_datetime(self.market.expires_at))

    def check(self, command, now):
        require(self.command_hash == command.payload_hash, "DISPATCH_AUTHORIZATION_INVALID", "Orders authorized another command.")
        validate_command_for_spec(command.model_dump(mode="json"), self.spec.model_dump(mode="json"))
        opening = command.order_group.action == "OPEN"
        if opening:
            require(within_entry_window(self.spec, now),
                    "ENTRY_WINDOW_CLOSED", "The confirmed entry window closed before native dispatch.")
        if opening and command.order_group.reservation_id is None:
            require(self.market is None and command.quote_snapshot_hash == self.spec.confirmation.review_snapshot_hash,
                "DISPATCH_AUTHORIZATION_INVALID", "Direct limit dispatch must retain the user's confirmed price review.")
        else:
            require(self.market is not None and self.market.snapshot_hash == command.quote_snapshot_hash
                    and self.market.query.context == command.order_group.execution_target,
                    "DISPATCH_AUTHORIZATION_INVALID", "Dispatch quote differs from the authorized command.")
        if self.needs_native_quote_check(command):
            target = command.order_group.execution_target
            require(target.broker == 'IBKR' and target.environment == 'PAPER' and self.market.query.purpose == 'PROTECTION',
                    "DISPATCH_AUTHORIZATION_INVALID", "This native route does not support refreshing the close quote.")
        checked, expiry = utc_datetime(self.checked_at), utc_datetime(self.valid_until)
        require(checked <= now < expiry <= utc_datetime(command.expires_at),
                "DISPATCH_AUTHORIZATION_EXPIRED", "Orders dispatch authorization is no longer current.")


class OptionDispatchReceipt(EvidenceModel):
    command_hash: Hash
    native: dict

    @model_validator(mode="after")
    def native_contract(self):
        option_from_payload(OptionOrderState, self.native)
        return self

    def check(self, command):
        state, group = option_from_payload(OptionOrderState, self.native), command.order_group
        require(self.command_hash == command.payload_hash and (state.command_id, state.client_order_id, state.requested_groups) ==
            (group.command_id, client_order_reference(group.execution_target, group.order_group_id), group.groups),
            "DISPATCH_RECEIPT_INVALID", "Native acknowledgement belongs to another command.")
        require({(leg.leg_id, leg.canonical_id) for leg in state.legs} == {(leg.leg_id, leg.contract_id) for leg in group.legs},
                "DISPATCH_RECEIPT_INVALID", "Native acknowledgement changed the exact legs.")
        return state


class OptionDispatchAuthorityClient(OptionServiceHttpClient):
    async def authorize_cancel(self, command):
        from .cancel import OptionCancelClient
        return await OptionCancelClient.authorize(self, command)

    async def authorize_option(self, command):
        result = OptionDispatchApproval.model_validate(await self._response("/internal/options/v1/order-groups/authorize-dispatch",
            command.order_group.execution_target, command.model_dump(mode="json")))
        result.check(command, datetime.now(timezone.utc))
        return result


class OptionRunnerDispatchClient(OptionServiceHttpClient):
    async def submit(self, command, *, recover=False):
        result = OptionDispatchReceipt.model_validate(await self._response(
            "/broker/options/v1/orders/receipt" if recover else "/broker/options/v1/orders/submit",
            command.order_group.execution_target, command.model_dump(mode="json")))
        result.check(command)
        return result
