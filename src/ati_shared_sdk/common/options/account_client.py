"""Scoped Account evidence transport; amounts and readiness are server-owned."""

from datetime import datetime, timezone
from urllib.parse import quote

from pydantic import Field, ValidationError, ValidationInfo, model_validator

from .account_evidence import account_key, AccountReconciliationEvidence, OptionAccountCapabilities, account_readiness_reasons, project_account_evidence
from .account_fees import AccountFeePage
from .canonical import digest, utc_datetime
from .errors import OptionDomainError, require
from .models import ExecutionTarget
from .service_http import OptionServiceHttpClient


class AccountEvidenceSnapshot(AccountReconciliationEvidence):
    capabilities: OptionAccountCapabilities
    account_sequence: int = Field(ge=1, le=2**53 - 1)
    recorded_at: str

    @model_validator(mode="after")
    def verify_checkpoint(self, info: ValidationInfo):
        require(self.capabilities.execution_target == self.observation.execution_target == self.ownership.execution_target,
                "EXECUTION_TARGET_CHANGED", "Account evidence sources disagree on execution context.")
        archive=(info.context or {}).get('closed_archive_financial_evidence') is True
        expected = project_account_evidence(self.observation, self.ownership, _financial_archive=archive)
        mandatory = set(expected.blocking_reasons) | account_readiness_reasons(
            self.observation, self.ownership, self.capabilities, utc_datetime(self.recorded_at))
        if archive:
            # A CLOSED archive replays its original financial reconciliation,
            # not today's admission policy. Checkpoints, inventory, ownership
            # and terminal receipts remain exact. Normal Account/entry reads
            # never provide this context and retain every current readiness gate.
            mandatory = set(expected.blocking_reasons)
        mismatches=[]
        if self.position_diffs != expected.position_diffs:
            mismatches.append('POSITION_DIFFS')
        if self.unallocated_lifecycle != expected.unallocated_lifecycle:
            mismatches.append('UNALLOCATED_LIFECYCLE')
        if self.unowned_order_refs != expected.unowned_order_refs:
            mismatches.append('UNOWNED_ORDER_REFS')
        if not mandatory <= set(self.blocking_reasons):
            mismatches.append('MISSING_REASONS:'+','.join(sorted(mandatory-set(self.blocking_reasons))))
        if self.blocking_reasons != sorted(set(self.blocking_reasons)):
            mismatches.append('REASON_ORDER')
        require(not mismatches,"ACCOUNT_EVIDENCE_INVALID",
            "Account evidence differs from its retained inputs: "+';'.join(mismatches))
        require(self.complete == (not self.blocking_reasons), "ACCOUNT_EVIDENCE_INVALID", "Account completeness contradicts its reasons.")
        require(self.checkpoint == digest({"evidence": expected.checkpoint, "capabilities": self.capabilities.model_dump(mode="json"),
            "account_sequence": self.account_sequence, "blocking_reasons": self.blocking_reasons}),
            "ACCOUNT_EVIDENCE_INVALID", "Account checkpoint contents changed.")
        recorded = utc_datetime(self.recorded_at)
        require(all(utc_datetime(value) <= recorded for value in (
            self.observation.received_at, self.ownership.as_of, self.capabilities.snapshot_at)),
            "TIME_INVALID", "Recorded account evidence precedes its observations.")
        return self

    def require_fresh(self, now=None, *, contract_ids=None):
        now = now or datetime.now(timezone.utc)
        require(now.tzinfo is not None and utc_datetime(self.recorded_at) <= now,
                "TIME_INVALID", "Evidence must be recorded before the admission decision.")
        position_times = (() if self.observation.uses_position_subscription else
                          (item.broker_as_of for item in self.observation.positions
                           if contract_ids is None or item.contract.contract_id in contract_ids))
        for value in (self.observation.as_of, self.ownership.as_of, *position_times):
            require(0 <= (now - utc_datetime(value)).total_seconds() <= 5,
                    "ACCOUNT_SNAPSHOT_STALE", "Admission requires fresh independent account and ownership evidence.")
        require(utc_datetime(self.capabilities.snapshot_at) <= now < utc_datetime(self.capabilities.valid_until),
                "ACCOUNT_CAPABILITIES_EXPIRED", "Account permissions need refresh.")
        return self


class OptionAccountClient(OptionServiceHttpClient):
    error_prefix = "ACCOUNT_EVIDENCE"

    async def import_flex_statement(self, request):
        from .flex import FlexStatementImport, FlexStatementReceipt
        request = FlexStatementImport.model_validate(request.model_dump(mode="json"))
        payload = await self._response(self._base(request.context) + "/lifecycle/flex/import", request.context,
            request.model_dump(mode="json"))
        try:
            result = FlexStatementReceipt.model_validate(payload)
            require(result.context == request.context and result.file_hash == request.file_hash,
                    "ACCOUNT_EVIDENCE_RESPONSE_INVALID", "Flex import receipt changed context or file.")
            return result
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ACCOUNT_EVIDENCE_RESPONSE_INVALID", "Invalid Flex import receipt.", status=502) from exc

    @staticmethod
    def _base(target):
        return "/internal/options/v1/accounts/" + quote(target.account_id, safe="")

    async def fees(self, target: ExecutionTarget, *, after_cursor: int = 0, limit: int = 100) -> AccountFeePage:
        require(type(after_cursor) is int and after_cursor >= 0 and type(limit) is int and 1 <= limit <= 200,
                "CURSOR_INVALID", "Use a nonnegative fee cursor and a limit from 1 to 200.")
        checked = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        payload = await self._response(self._base(checked) + "/fees", checked,
            query_params={"after_cursor": after_cursor, "limit": limit})
        try:
            result = AccountFeePage.model_validate(payload)
            require(account_key(result.execution_target) == account_key(checked), "EXECUTION_TARGET_CHANGED", "Account returned another fee context.")
            require(len(result.fees) <= limit and all(row.cursor > after_cursor for row in result.fees) and
                    (bool(result.fees) or result.next_cursor == after_cursor),
                    "FEE_EVIDENCE_INVALID", "Account returned fees outside the requested page.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ACCOUNT_EVIDENCE_RESPONSE_INVALID", "Account fees are malformed or mismatched.", status=502) from exc
        return result

    async def capabilities(self, target: ExecutionTarget) -> OptionAccountCapabilities:
        checked = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        payload = await self._response(self._base(checked) + "/capabilities", checked)
        try:
            result = OptionAccountCapabilities.model_validate(payload)
            require(account_key(result.execution_target) == account_key(checked), "EXECUTION_TARGET_CHANGED", "Account returned another permission context.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ACCOUNT_EVIDENCE_RESPONSE_INVALID", "Account permissions are malformed or mismatched.", status=502) from exc
        return result

    async def snapshot(self, target: ExecutionTarget, *, refresh: bool = False) -> AccountEvidenceSnapshot:
        require(type(refresh) is bool, "ACCOUNT_REQUEST_INVALID", "Refresh must be explicit boolean.")
        checked = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        payload = await self._response(self._base(checked) + "/snapshots", checked, dict(context=checked.model_dump(mode="json"),
            refresh=refresh, max_age_ms=5000, include_positions=True, include_open_orders=True))
        try:
            result = AccountEvidenceSnapshot.model_validate(payload)
            require(account_key(result.observation.execution_target) == account_key(checked), "EXECUTION_TARGET_CHANGED", "Account returned another snapshot context.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ACCOUNT_EVIDENCE_RESPONSE_INVALID", "Account snapshot is malformed or mismatched.", status=502) from exc
        return result
