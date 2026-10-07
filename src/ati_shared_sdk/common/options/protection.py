"""Private Guardian control envelopes; callers cannot supply positions or leases."""

from typing import Literal
from urllib.parse import quote

from pydantic import field_validator

from .account_evidence import EvidenceModel, Identifier
from .canonical import decimal_string, decimal_value
from .errors import require
from .models import ExecutionTarget, OptionExecutionSpec, ProtectionSession
from .orders_control import Epoch
from .service_http import OptionServiceHttpClient


class ProtectionCommand(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: Epoch


class ProtectionTighten(ProtectionCommand):
    new_stop_value: str
    reason: Identifier

    @field_validator("new_stop_value")
    @classmethod
    def exact_stop(cls, value):
        return decimal_string(decimal_value(value))


class ProtectionCloseRequest(ProtectionCommand):
    reason: Literal["USER", "GLOBAL_HALT", "TIME", "STOP", "ASSIGNMENT"]
    requested_groups: Epoch | None = None


class ProtectionDetails(EvidenceModel):
    session: ProtectionSession
    spec: OptionExecutionSpec
    reservation_id: Identifier
    health_reasons: list[str]
    active_close_intent_id: Identifier | None
    close_reason: str | None
    requested_groups: Epoch | None


class OptionProtectionClient(OptionServiceHttpClient):
    error_prefix = "PROTECTION"

    async def _read(self, session_id, target, operation=None, request=None):
        require(type(session_id) is str and 0 < len(session_id) <= 128,
                "PROTECTION_REQUEST_INVALID", "A protection session ID is required.")
        path = "/internal/options/v1/protection-sessions/" + quote(session_id, safe="")
        result = ProtectionDetails.model_validate(await self._response(
            path + "/" + operation if operation else path, target,
            request.model_dump(mode="json") if request else None, expected_status=202 if operation == "close-requests" else 200))
        require(result.session.execution_target == target and result.session.protection_session_id == session_id,
                "EXECUTION_TARGET_CHANGED", "Risk returned another protection session.")
        return result

    async def get(self, session_id: str, target: ExecutionTarget) -> ProtectionDetails:
        return await self._read(session_id, ExecutionTarget.model_validate(target.model_dump(mode="json")))

    async def tighten(self, session_id: str, request: ProtectionTighten) -> ProtectionDetails:
        checked = ProtectionTighten.model_validate(request.model_dump(mode="json"))
        return await self._read(session_id, checked.context, "tighten", checked)

    async def request_close(self, session_id: str, request: ProtectionCloseRequest) -> ProtectionDetails:
        checked = ProtectionCloseRequest.model_validate(request.model_dump(mode="json"))
        return await self._read(session_id, checked.context, "close-requests", checked)
