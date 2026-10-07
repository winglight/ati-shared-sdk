"""Private Guardian control envelopes; callers cannot supply positions or leases."""

from typing import Literal
from urllib.parse import quote

from pydantic import Field, field_validator, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, OrdersOwnershipEvidence, Quantity, account_key
from .account_client import AccountEvidenceSnapshot
from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .economics import split_inventory
from .errors import OptionDomainError, require
from .models import ExecutionTarget, OptionExecutionSpec, OrderGroup, ProtectionSession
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


class ProtectionOrdersQuery(EvidenceModel):
    context: ExecutionTarget
    protection_session_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    plan_hash: Hash


class ProtectionGroupEvidence(EvidenceModel):
    order_group: OrderGroup
    resource_version: Epoch
    active_close: bool
    progress_reasons: list[Identifier]


class ProtectionLotEvidence(EvidenceModel):
    lot_id: Identifier
    leg_id: Identifier
    contract_id: Identifier
    signed_remaining_contracts: Quantity
    reserved_close_contracts: int = Field(ge=0, le=2**53 - 1)


class ProtectionOrdersEvidence(EvidenceModel):
    query: ProtectionOrdersQuery
    ownership: OrdersOwnershipEvidence
    financial_sequence: int = Field(ge=0, le=2**53 - 1)
    raw_sequence: int = Field(ge=0, le=2**53 - 1)
    groups: list[ProtectionGroupEvidence] = Field(max_length=10000)
    lots: list[ProtectionLotEvidence] = Field(max_length=10000)
    checkpoint: Hash

    @model_validator(mode="after")
    def check_scope(self):
        query = self.query
        require(self.ownership.execution_target == query.context, "EXECUTION_TARGET_CHANGED", "Protection ownership context differs.")
        require(len({item.order_group.order_group_id for item in self.groups}) == len(self.groups)
                and len({item.lot_id for item in self.lots}) == len(self.lots), "OWNERSHIP_CONFLICT", "Duplicate protection evidence.")
        for item in self.groups:
            group = item.order_group
            require(account_key(group.execution_target) == account_key(query.context) and
                    (group.basket_id, group.round_id, group.plan_hash, group.protection_session_id) ==
                    (query.basket_id, query.round_id, query.plan_hash, query.protection_session_id),
                    "PROTECTION_SCOPE_CONFLICT", "Orders group differs from the frozen protection scope.")
        selected = {lot.lot_id: lot for lot in self.ownership.lots if (lot.basket_id, lot.round_id) == (query.basket_id, query.round_id)}
        require(set(selected) == {lot.lot_id for lot in self.lots} and all(
            (selected[lot.lot_id].contract_id, selected[lot.lot_id].signed_remaining_contracts) ==
            (lot.contract_id, lot.signed_remaining_contracts) for lot in self.lots),
            "OWNERSHIP_CONFLICT", "Session quantities differ from Orders financial ownership.")
        require(self.checkpoint == digest(self.model_dump(mode="json", exclude={"checkpoint"})),
                "PROTECTION_EVIDENCE_INVALID", "Protection snapshot contents changed.")
        return self


class ProtectionDetails(EvidenceModel):
    session: ProtectionSession
    spec: OptionExecutionSpec
    reservation_id: Identifier
    health_reasons: list[str]
    active_close_intent_id: Identifier | None
    close_reason: str | None
    requested_groups: Epoch | None
    orders_evidence: ProtectionOrdersEvidence | None = None
    account_evidence: AccountEvidenceSnapshot | None = None


def reconcile_protection(details, orders, account, *, now):
    """Reduce verified Orders quantities plus independent Account observations.

    Neither zero quantity, terminal parent status nor lease recovery is a
    terminal-release proof. This reducer never emits CLOSED or a send permit.
    """
    state, spec, query = details.session, details.spec, orders.query
    require((query.context, query.protection_session_id, query.basket_id, query.round_id, query.plan_hash) ==
            (state.execution_target, state.protection_session_id, spec.basket_id, state.round_id, state.plan_hash),
            "PROTECTION_SCOPE_CONFLICT", "Observed Orders facts differ from the frozen protection session.")
    contracts = {leg.leg_id: leg.contract.contract_id for leg in spec.legs}
    actual = {leg.leg_id: 0 for leg in spec.legs}
    for lot in orders.lots:
        require(contracts.get(lot.leg_id) == lot.contract_id, "PROTECTION_SCOPE_CONFLICT", "Owned lot differs from its frozen leg.")
        actual[lot.leg_id] += lot.signed_remaining_contracts
    inventory = split_inventory(spec.legs, actual)
    reasons = set(orders.ownership.quality_reasons)
    unresolved = not orders.ownership.complete
    if not 0 <= (now - utc_datetime(orders.ownership.as_of)).total_seconds() <= 5:
        reasons.add("ORDERS_EVIDENCE_STALE")
        unresolved = True
    lifecycle = False
    if account is None:
        reasons.add("ACCOUNT_EVIDENCE_UNAVAILABLE")
        unresolved = True
    else:
        require(account.observation.execution_target == query.context, "EXECUTION_TARGET_CHANGED", "Account evidence differs from protection context.")
        reasons.update(account.blocking_reasons)
        unresolved |= not account.complete
        try:
            account.require_fresh(now)
        except OptionDomainError as exc:
            reasons.add(exc.code)
            unresolved = True
        # Independently collected snapshots can have different timestamps and
        # checkpoint IDs; their complete lot attribution and quantities must agree.
        own = {lot.lot_id: lot.model_dump(mode="json") for lot in orders.ownership.lots}
        observed = {lot.lot_id: lot.model_dump(mode="json") for lot in account.ownership.lots}
        if own != observed:
            reasons.add("OWNERSHIP_CHECKPOINT_CHANGED")
            unresolved = True
        lifecycle = any(event.contract_id in set(contracts.values()) and
            event.revision_ref in account.unallocated_lifecycle for event in account.observation.lifecycle_events)
        if lifecycle:
            reasons.add("DELIVERY_REVIEW")
    active = [item.order_group.order_group_id for item in orders.groups if item.active_close]
    require(len(active) <= 1, "CLOSE_OWNERSHIP_CONFLICT", "Multiple Orders close slots exist for this session.")
    nonzero = any(actual.values())
    if inventory.residual or lifecycle:
        status = "RESIDUAL_EXPOSURE"
        reasons.add("RESIDUAL_RECONCILIATION_REQUIRED")
    elif unresolved:
        status = "RECOVERING"
    elif not nonzero and (orders.lots or any(leg.signed_contracts for leg in state.actual_legs)):
        status = "FLAT_PENDING_RECONCILE"
        reasons.add("TERMINAL_RECONCILIATION_REQUIRED")
    elif active:
        status = "EXIT_WORKING"
    elif details.active_close_intent_id:
        status = "EXIT_REQUESTED"
    elif nonzero:
        status = "ARMED"
    else:
        status = "PREPARED"
    # Market evaluation and Orders dispatch are subsequent integrations. Merely
    # consuming fills must not claim that the full Guardian is ready for entry.
    reasons.update({"MARKET_EVALUATION_REQUIRED", "EXIT_EXECUTION_REQUIRED"})
    return dict(status=status, actual_legs=[dict(leg_id=key, signed_contracts=actual[key]) for key in sorted(actual)],
                active_close_group_id=active[0] if active else None), sorted(reasons)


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
