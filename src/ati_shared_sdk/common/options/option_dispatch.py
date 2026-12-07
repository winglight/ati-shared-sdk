"""Authenticated option dispatch approval and exact native receipts."""

from datetime import datetime, timezone
import re

from algo_trader_broker_sdk.options import OptionOrderState, option_from_payload
from pydantic import ValidationError, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import digest, utc_datetime, utc_string
from .schedule import within_entry_window
from .errors import OptionDomainError, require
from .entry_preflight import EntryPreflightError, EntryPreflightEvidence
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
        """Compatibility for older Runner versions sharing this SDK checkout."""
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
        if not opening:
            require(self.market.executable and self.market.query.purpose == "PROTECTION",
                    "DISPATCH_AUTHORIZATION_INVALID", "The fixed close must bind its original executable protection quote.")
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


def native_no_effect_snapshot_hash(record) -> str:
    """Bind Runner's validation to the same durable attempt Orders will lock."""
    return digest({
        "phase": record["phase"],
        "command_hash": record["command_hash"],
        "request_payload": record["request_payload"],
        "native_payload": record["native_payload"],
        "prepared_native_payload": record["prepared_native_payload"],
        "prepared_native_hash": record["prepared_native_hash"],
        "no_effect_proof": record["no_effect_proof"],
        "no_effect_hash": record["no_effect_hash"],
        "created_at": utc_string(record["created_at"].replace(tzinfo=timezone.utc)),
    })


class OptionDispatchNoEffect(OptionDomainError):
    def __init__(self, message: str, snapshot_hash: str, *, status: int = 422):
        super().__init__("OPTION_DISPATCH_NOT_STARTED", message, status=status)
        self.snapshot_hash = snapshot_hash

    def response(self, correlation_id: str, *, current_version: int | None = None) -> dict:
        result = super().response(correlation_id, current_version=current_version)
        result["error"]["no_effect_snapshot_hash"] = self.snapshot_hash
        return result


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
    def _service_error(self, error, status):
        snapshot_hash = error.get("no_effect_snapshot_hash")
        if (error["code"] == "OPTION_DISPATCH_NOT_STARTED" and isinstance(snapshot_hash, str)
                and re.fullmatch(r"[0-9a-f]{64}", snapshot_hash)):
            return OptionDispatchNoEffect(error["message"], snapshot_hash, status=status)
        if error['code'] in {'ENTRY_PROTECTION_ALREADY_TRIGGERED', 'ENTRY_SESSION_CLOSED'} and 'entry_preflight' in error:
            try:
                evidence = EntryPreflightEvidence.model_validate(error['entry_preflight'])
            except (ValidationError, OptionDomainError):
                pass
            else:
                return EntryPreflightError(error['code'], error['message'], evidence, status=status)
        return super()._service_error(error, status)

    async def submit(self, command, *, recover=False):
        result = OptionDispatchReceipt.model_validate(await self._response(
            "/broker/options/v1/orders/receipt" if recover else "/broker/options/v1/orders/submit",
            command.order_group.execution_target, command.model_dump(mode="json")))
        result.check(command)
        return result
