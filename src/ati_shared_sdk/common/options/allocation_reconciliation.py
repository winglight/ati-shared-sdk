"""Proof of a native execution correction to released close consumption."""

from pydantic import Field, model_validator

from .account_client import AccountEvidenceSnapshot
from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import digest, utc_datetime
from .errors import require
from .models import Fill
from .protection import ProtectionOrdersEvidence, ProtectionTerminalGroup, ProtectionTerminalRequest, require_terminal_orders

ALLOCATION_CHANGED = "EXECUTION_AFTER_ALLOCATION_RELEASE"


class AllocationConsumptionChange(EvidenceModel):
    group_id: Identifier
    lot_id: Identifier
    leg_id: Identifier
    contracts: int = Field(ge=1, le=2**53 - 1)
    released_consumed_contracts: int = Field(ge=0, le=2**53 - 1)
    previous_consumed_contracts: int = Field(ge=0, le=2**53 - 1)
    reconciled_consumed_contracts: int = Field(ge=0, le=2**53 - 1)
    previous_receipt_hash: Hash | None = None


def require_allocation_reconciliation(orders, account, *, now):
    if account is None:
        require(any(ALLOCATION_CHANGED in item.progress_reasons for item in orders.groups),
                "ALLOCATION_RECONCILIATION_BLOCKED", "The correction must belong to this round.")
        require_terminal_orders(orders, None, now=now, allowed_progress={ALLOCATION_CHANGED})
        return
    allowed = {ALLOCATION_CHANGED, "TERMINAL_EXPOSURE_RECOVERY_REQUIRED"}
    require(ALLOCATION_CHANGED in orders.ownership.quality_reasons
            and set(orders.ownership.quality_reasons) <= allowed and not orders.ownership.unresolved_order_refs,
            "ALLOCATION_RECONCILIATION_BLOCKED", "Only the released-consumption difference can be reconciled here.")
    require(bool(orders.groups) and all(item.order_group.status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
            and not item.progress_reasons for item in orders.groups),
            "TERMINAL_ORDERS_UNRESOLVED", "Reconcile every existing order before changing a released-consumption baseline.")
    require(0 <= (now - utc_datetime(orders.ownership.as_of)).total_seconds() <= 5,
            "ORDERS_EVIDENCE_STALE", "Allocation reconciliation needs current financial quantities.")
    account.require_fresh(now)
    require(account.observation.execution_target == orders.query.context
            and set(account.blocking_reasons) <= allowed | {"OWNERSHIP_INCOMPLETE"}
            and not account.unowned_order_refs and not account.unallocated_lifecycle
            and all(not item.blocking_reasons and item.unallocated_signed_contracts == 0 for item in account.position_diffs),
            "ACCOUNT_RECONCILIATION_REQUIRED", "Independent broker positions, terminal orders and sources must agree.")
    require(account.ownership.lots == orders.ownership.lots
            and set(account.ownership.owned_order_refs) == set(orders.ownership.owned_order_refs),
            "OWNERSHIP_CHECKPOINT_CHANGED", "Account must observe the current exact financial inventory.")


class ProtectionAllocationReceipt(EvidenceModel):
    request: ProtectionTerminalRequest
    orders: ProtectionOrdersEvidence
    account: AccountEvidenceSnapshot | None
    terminal_groups: list[ProtectionTerminalGroup]
    changes: list[AllocationConsumptionChange] = Field(min_length=1, max_length=10000)
    current_fills: list[Fill] = Field(max_length=10000)
    checked_at: str
    receipt_hash: Hash

    @model_validator(mode="after")
    def verify(self):
        require(self.request.unaccepted_command is None and self.request.query == self.orders.query,
                "ALLOCATION_SCOPE_CONFLICT", "Consumption reconciliation must bind its retained protected round.")
        require_allocation_reconciliation(self.orders, self.account, now=utc_datetime(self.checked_at))
        groups = {item.order_group.order_group_id: item.order_group for item in self.orders.groups}
        cutoff = self.checked_at if self.account is None else self.account.observation.as_of
        require([item.group_id for item in self.terminal_groups] == sorted(groups)
                and all(utc_datetime(item.effective_at) <= utc_datetime(cutoff) for item in self.terminal_groups),
                "BROKER_TERMINAL_REQUIRED", "Original terminal facts must precede the checked source.")
        require(len({(item.group_id, item.lot_id) for item in self.changes}) == len(self.changes)
                and all(item.group_id in groups and groups[item.group_id].action != "OPEN"
                    and item.previous_consumed_contracts != item.reconciled_consumed_contracts
                    and max(item.released_consumed_contracts, item.previous_consumed_contracts, item.reconciled_consumed_contracts) <= item.contracts
                    for item in self.changes),
                "ALLOCATION_EVIDENCE_INVALID", "The receipt must retain distinct changed close allocations without clipping overfills.")
        changed = {item.group_id for item in self.changes}
        require(len({fill.fill_id for fill in self.current_fills}) == len(self.current_fills)
                and all(fill.order_group_id in changed and any(
                    (leg.leg_id, leg.contract_id, leg.side) == (fill.leg_id, fill.contract_id, fill.side)
                    for leg in groups[fill.order_group_id].legs) for fill in self.current_fills),
                "FILL_IDENTITY_CONFLICT", "Current revisions must retain their original close-group identity.")
        require(self.receipt_hash == digest(self.model_dump(mode="json", exclude={"receipt_hash"})),
                "ALLOCATION_EVIDENCE_INVALID", "Allocation reconciliation contents changed.")
        return self
