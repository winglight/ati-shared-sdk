"""Typed Orders-to-Risk admission client with scoped, immutable command receipts."""

from urllib.parse import quote

from pydantic import ValidationError

from .canonical import decimal_value, digest, utc_datetime
from .account_evidence import account_key
from .errors import OptionDomainError, require
from .exposure import ExposureCommit, ExposureRelease, ExposureReserve, ExposureReflect
from .models import ExecutionTarget, Reservation
from .service_http import OptionServiceHttpClient


class ExposureClient(OptionServiceHttpClient):
    error_prefix = "EXPOSURE"
    _base = "/internal/exposure/v1/reservations"

    async def activate_account(self, request):
        from .admission_activation import AccountAdmissionActivate, AccountAdmissionReceipt
        request = AccountAdmissionActivate.model_validate(request.model_dump(mode="json"))
        body = request.model_dump(mode="json")
        result = AccountAdmissionReceipt.model_validate(await self._response(
            "/internal/exposure/v1/accounts/activate", request.context, body))
        require((result.context, result.command_id, result.request_hash) == (request.context, request.command_id, digest(body)),
                "ADMISSION_RECEIPT_CONFLICT", "Risk activated another account or command.")
        return result

    @classmethod
    def _path_for(cls, reservation_id):
        require(type(reservation_id) is str and 0 < len(reservation_id) <= 128 and reservation_id == reservation_id.strip(),
                "EXPOSURE_REQUEST_INVALID", "A bounded reservation ID is required.")
        return cls._base + "/" + quote(reservation_id, safe="")

    @staticmethod
    def _checked(payload, target, reservation_id=None):
        result = Reservation.model_validate(payload)
        require(account_key(result.execution_target) == account_key(target) and (reservation_id is None or result.reservation_id == reservation_id),
                "EXECUTION_TARGET_CHANGED", "Risk returned another reservation context.")
        held, remaining = decimal_value(result.held_bp_cash), decimal_value(result.remaining_bp_cash)
        require(held >= remaining >= 0 and decimal_value(result.held_risk_cash) >= 0,
                "EXPOSURE_RECEIPT_CONFLICT", "Reservation has inconsistent financial amounts.")
        if result.status == "HELD":
            require(result.expires_at is not None and utc_datetime(result.expires_at) > utc_datetime(result.created_at) and
                    result.bound_order_group_id is None and result.bound_legacy_order_id is None,
                    "EXPOSURE_RECEIPT_CONFLICT", "Held reservation has no order binding and requires bounded validity.")
        if result.status in {"COMMITTED", "REFLECTED"}:
            bound, other = ((result.bound_order_group_id, result.bound_legacy_order_id) if result.owner_domain == "OPTIONS"
                            else (result.bound_legacy_order_id, result.bound_order_group_id))
            require(bound is not None and other is None and result.expires_at is None and result.resource_version >= 2,
                    "EXPOSURE_RECEIPT_CONFLICT", "Committed reservation requires a unique order binding.")
        if result.status in {"RELEASED", "EXPIRED"}:
            require(remaining == 0, "EXPOSURE_RECEIPT_CONFLICT", "Released or expired reservations must have zero remaining buying power.")
        if result.status == "REFLECTED":
            # A cash callback settles executed quantities with the original
            # reserve intact. Legacy booked receipts can also carry zero.
            valid = {0} if result.owner_domain == "OPTIONS" else {0, held}
            require(remaining in valid, "EXPOSURE_RECEIPT_CONFLICT", "Unexpected remaining buying power for a settled reservation.")
        return result

    @staticmethod
    def _invalid():
        return OptionDomainError("EXPOSURE_RESPONSE_INVALID", "Risk returned an invalid or mismatched reservation receipt.", status=502)

    async def reserve(self, request: ExposureReserve) -> Reservation:
        checked = ExposureReserve.model_validate(request.model_dump(mode="json"))
        claim, target = checked.claim, checked.claim.execution_target
        payload = await self._response(self._base, target, checked.model_dump(mode="json"))
        try:
            result = self._checked(payload, target)
            require((result.command_id, result.owner_domain, result.owner_id, result.claim_hash, result.account_checkpoint) ==
                    (claim.command_id, claim.owner_domain, claim.owner_id, digest(claim.model_dump(mode="json")), checked.account_checkpoint),
                    "CONTENT_HASH_CONFLICT", "Risk receipt differs from the reserved claim.")
            require(result.status == "HELD" and result.bound_order_group_id is None and result.bound_legacy_order_id is None and
                    result.expires_at is not None and result.resource_version == 1 and
                    utc_datetime(result.expires_at) <= utc_datetime(claim.expires_at) and
                    decimal_value(result.held_bp_cash) == decimal_value(claim.required_buying_power) == decimal_value(result.remaining_bp_cash) and
                    decimal_value(result.held_risk_cash) == decimal_value(claim.incremental_max_loss_cash),
                    "EXPOSURE_RECEIPT_CONFLICT", "Reserve must return its original held receipt.")
        except (ValidationError, OptionDomainError) as exc:
            raise self._invalid() from exc
        return result

    async def get(self, reservation_id: str, target: ExecutionTarget) -> Reservation:
        target = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        payload = await self._response(self._path_for(reservation_id), target)
        try:
            return self._checked(payload, target, reservation_id)
        except (ValidationError, OptionDomainError) as exc:
            raise self._invalid() from exc

    async def adjust(self, reservation_id, request):
        from .exposure import ExposureAdjust
        checked = ExposureAdjust.model_validate(request.model_dump(mode="json"))
        payload = await self._response(self._path_for(reservation_id) + "/adjust", checked.context, checked.model_dump(mode="json"))
        try:
            result = self._checked(payload, checked.context, reservation_id)
            claim = checked.replacement.claim
            require(result.status == "HELD" and result.resource_version == checked.expected_version + 1
                    and (result.command_id, result.owner_domain, result.owner_id, result.claim_hash, result.account_checkpoint) ==
                    (claim.command_id, claim.owner_domain, claim.owner_id, digest(claim.model_dump(mode="json")), checked.replacement.account_checkpoint)
                    and result.expires_at is not None and utc_datetime(result.expires_at) <= utc_datetime(claim.expires_at)
                    and decimal_value(result.held_bp_cash) == decimal_value(result.remaining_bp_cash) == decimal_value(claim.required_buying_power)
                    and decimal_value(result.held_risk_cash) == decimal_value(claim.incremental_max_loss_cash),
                    "EXPOSURE_RECEIPT_CONFLICT", "Adjustment must return its original unclaimed replacement receipt.")
            return result
        except (ValidationError, OptionDomainError) as exc:
            raise self._invalid() from exc

    async def claim(self, reservation_id: str, request: ExposureCommit) -> Reservation:
        checked = ExposureCommit.model_validate(request.model_dump(mode="json"))
        payload = await self._response(self._path_for(reservation_id) + "/claim", checked.context, checked.model_dump(mode="json"))
        try:
            result = self._checked(payload, checked.context, reservation_id)
            bound = result.bound_order_group_id if result.owner_domain == "OPTIONS" else result.bound_legacy_order_id
            require(result.status in {"COMMITTED", "REFLECTED"} and bound == checked.order_id and result.expires_at is None,
                    "EXPOSURE_RECEIPT_CONFLICT", "Risk did not bind the requested order.")
        except (ValidationError, OptionDomainError) as exc:
            raise self._invalid() from exc
        return result

    async def release(self, reservation_id: str, request: ExposureRelease) -> Reservation:
        checked = ExposureRelease.model_validate(request.model_dump(mode="json"))
        payload = await self._response(self._path_for(reservation_id) + "/release", checked.context, checked.model_dump(mode="json"))
        try:
            result = self._checked(payload, checked.context, reservation_id)
            require(result.status in {"RELEASED", "EXPIRED"} and decimal_value(result.remaining_bp_cash) == 0,
                    "EXPOSURE_RECEIPT_CONFLICT", "Risk did not release the reservation.")
        except (ValidationError, OptionDomainError) as exc:
            raise self._invalid() from exc
        return result

    async def reflect(self, reservation_id: str, request: ExposureReflect) -> Reservation:
        checked = ExposureReflect.model_validate(request.model_dump(mode="json"))
        payload = await self._response(self._path_for(reservation_id) + "/reflect", checked.context, checked.model_dump(mode="json"))
        try:
            result = self._checked(payload, checked.context, reservation_id)
            require(result.status == "REFLECTED", "EXPOSURE_RECEIPT_CONFLICT", "Risk did not confirm cash settlement.")
        except (ValidationError, OptionDomainError) as exc:
            raise self._invalid() from exc
        return result
