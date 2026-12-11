"""Scoped cancellation commands; acceptance is never a terminal order fact."""

from datetime import datetime, timezone
from urllib.parse import quote
from typing import Literal

from algo_trader_broker_sdk.options import OptionCancelAcknowledgement, option_from_payload
from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, execution_account_key
from .canonical import digest, utc_datetime
from .errors import require
from .models import ExecutionTarget, OptionOrderGroupCommand, CommandAccepted
from .service_http import OptionServiceHttpClient


class OptionCancelRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: int = Field(ge=1)
    reason: Identifier


class OptionCancelCommand(EvidenceModel):
    request: OptionCancelRequest
    original: OptionOrderGroupCommand
    parent_order_ref: Identifier
    guardian_instance_id: Identifier
    guardian_epoch: int = Field(ge=1)

    @model_validator(mode="after")
    def scope(self):
        require(execution_account_key(self.request.context) == execution_account_key(self.original.order_group.execution_target),
                "EXECUTION_TARGET_CHANGED", "Cancellation belongs to another order account.")
        return self

    @property
    def command_hash(self):
        return digest(self.model_dump(mode="json"))


class OptionUnsentCancellation(EvidenceModel):
    """Orders' durable local abort; it is not a broker cancellation receipt."""
    kind: Literal["NOT_SENT"] = "NOT_SENT"
    request: OptionCancelRequest
    original: OptionOrderGroupCommand
    issuer: Literal["options", "risk", "EMERGENCY"]
    guardian_instance_id: Identifier
    guardian_epoch: int = Field(ge=1)
    canceled_at: str

    @model_validator(mode="after")
    def scope(self):
        require(execution_account_key(self.request.context) == execution_account_key(self.original.order_group.execution_target)
                and (self.issuer in {"risk", "EMERGENCY"} or self.original.order_group.action == "OPEN"),
                "UNSENT_CANCELLATION_INVALID", "Local cancellation must retain the exact order and authorized issuer.")
        utc_datetime(self.canceled_at)
        return self

    @property
    def command_hash(self):
        return digest(self.model_dump(mode="json"))


class OptionCancelApproval(EvidenceModel):
    command_hash: Hash
    checked_at: str
    valid_until: str

    def check(self, command, now):
        require(self.command_hash == command.command_hash and utc_datetime(self.checked_at) <= now < utc_datetime(self.valid_until)
                and (utc_datetime(self.valid_until) - utc_datetime(self.checked_at)).total_seconds() <= 2,
                "CANCEL_AUTHORIZATION_EXPIRED", "Cancellation needs current exact Orders authorization.")


class OptionCancelReceipt(EvidenceModel):
    command_hash: Hash
    native: dict

    @model_validator(mode="after")
    def shape(self):
        option_from_payload(OptionCancelAcknowledgement, self.native)
        return self

    def check(self, command):
        native = option_from_payload(OptionCancelAcknowledgement, self.native)
        require(self.command_hash == command.command_hash and (native.command_id, native.parent_order_ref) ==
                (command.request.command_id, command.parent_order_ref), "CANCEL_RECEIPT_INVALID", "Cancellation acknowledgement changed identity.")
        return native


class OptionCancelClient(OptionServiceHttpClient):
    async def request_cancel(self, group_id, request):
        request = OptionCancelRequest.model_validate(request.model_dump(mode="json"))
        result = CommandAccepted.model_validate(await self._response("/internal/options/v1/order-groups/" + quote(group_id, safe="") + "/cancel",
            request.context, request.model_dump(mode="json"), expected_status=202))
        require((result.command_id, result.resource_id) == (request.command_id, group_id), "CANCEL_RECEIPT_INVALID", "Orders accepted another cancellation.")
        return result

    async def authorize(self, command):
        result = OptionCancelApproval.model_validate(await self._response("/internal/options/v1/order-groups/authorize-cancel",
            command.request.context, command.model_dump(mode="json")))
        result.check(command, datetime.now(timezone.utc))
        return result

    async def dispatch(self, command, *, recover=False):
        result = OptionCancelReceipt.model_validate(await self._response(
            "/broker/options/v1/orders/cancel-receipt" if recover else "/broker/options/v1/orders/cancel",
            command.request.context, command.model_dump(mode="json")))
        result.check(command)
        return result
