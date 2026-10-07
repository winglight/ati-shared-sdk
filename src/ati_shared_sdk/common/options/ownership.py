"""Exact, replayable owned-lot projection from current unique leg executions.

Orders provides deduplicated latest revisions from its financial authority.
Broker positions and parent summaries are never inputs. Close overfills and
opening busts can produce opposite exposure: preserve it and require review.
"""

from dataclasses import dataclass, field
from typing import Mapping, Sequence

from .account_evidence import account_key
from .canonical import digest
from .errors import require
from .models import ClosingLotAllocation, ExecutionTarget, Fill, OrderGroup


def owned_lot_id(target: ExecutionTarget, fill_id: str) -> str:
    return "lot_" + digest([account_key(target), fill_id])


@dataclass
class LotProjection:
    lot_id: str
    fill_id: str
    order_group_id: str
    basket_id: str
    round_id: str
    leg_id: str
    contract_id: str
    direction: int
    open_contracts: int
    closed_contracts: int = 0
    reserved_contracts: int = 0

    @property
    def signed_remaining(self):
        return self.direction * (self.open_contracts - self.closed_contracts)


@dataclass
class OwnershipProjection:
    lots: dict[str, LotProjection] = field(default_factory=dict)
    leg_fills: dict[tuple[str, str], int] = field(default_factory=dict)
    consumed: dict[tuple[str, str], int] = field(default_factory=dict)
    reasons: set[str] = field(default_factory=set)
    allocated_lifecycle_refs: set[str] = field(default_factory=set)


def project_owned_lots(target: ExecutionTarget, groups: Mapping[str, OrderGroup], fills: Sequence[Fill], *,
                       allocations: Mapping[str, Sequence[ClosingLotAllocation]],
                       released_groups: frozenset[str] = frozenset(),
                       released_consumed: Mapping[tuple[str, str], int] | None = None) -> OwnershipProjection:
    result = OwnershipProjection()
    require(len({fill.fill_id for fill in fills}) == len(fills), "FILL_IDENTITY_CONFLICT", "Ownership needs one current revision per fill.")
    require(len({(fill.source, fill.broker_execution_id, fill.contract_id) for fill in fills}) == len(fills),
            "FILL_IDENTITY_CONFLICT", "Ownership needs unique native executions.")
    for fill in fills:
        group = groups.get(fill.order_group_id)
        if group is None:
            result.reasons.add("UNJOURNALED_EXECUTION")
            continue
        require(account_key(group.execution_target) == account_key(target), "EXECUTION_TARGET_CHANGED", "Group belongs to another financial account.")
        leg = next((leg for leg in group.legs if leg.leg_id == fill.leg_id), None)
        require(leg is not None and (leg.contract_id, leg.side) == (fill.contract_id, fill.side),
                "FILL_IDENTITY_CONFLICT", "Execution changed its immutable leg attribution.")
        quantity = 0 if fill.is_bust else fill.contracts
        key = (group.order_group_id, fill.leg_id)
        result.leg_fills[key] = result.leg_fills.get(key, 0) + quantity
        if group.action == "OPEN":
            identity = owned_lot_id(target, fill.fill_id)
            result.lots[identity] = LotProjection(identity, fill.fill_id, group.order_group_id, group.basket_id,
                group.round_id, fill.leg_id, fill.contract_id, 1 if fill.side == "BUY" else -1, quantity)
    for group_id, group in groups.items():
        require(account_key(group.execution_target) == account_key(target), "EXECUTION_TARGET_CHANGED", "Group belongs to another financial account.")
        for leg in group.legs:
            actual = result.leg_fills.get((group_id, leg.leg_id), 0)
            if actual > group.groups * leg.ratio_qty:
                result.reasons.add("ORDER_OVERFILLED")
            if group.action == "OPEN":
                continue
            choices = sorted([value for value in allocations.get(group_id, ()) if value.leg_id == leg.leg_id], key=lambda value: value.lot_id)
            if not choices or sum(value.contracts for value in choices) != group.groups * leg.ratio_qty:
                result.reasons.add("CLOSE_ALLOCATION_INCOMPLETE")
                continue
            remaining = actual
            for index, allocation in enumerate(choices):
                lot = result.lots.get(allocation.lot_id)
                if lot is None:
                    result.reasons.add("CLOSE_LOT_MISSING")
                    continue
                require((lot.basket_id, lot.round_id, lot.leg_id, lot.contract_id) ==
                        (group.basket_id, group.round_id, leg.leg_id, leg.contract_id) and
                        lot.direction == (1 if leg.side == "SELL" else -1),
                        "CLOSE_OWNERSHIP_CONFLICT", "Close allocation must reduce its original owned leg.")
                # Excess goes to the final allocated lot, retaining the exact
                # economic quantity rather than clipping to requested size.
                consumed = remaining if index == len(choices) - 1 else min(remaining, allocation.contracts)
                remaining -= consumed
                result.consumed[(group_id, lot.lot_id)] = consumed
                lot.closed_contracts += consumed
                if group_id not in released_groups:
                    lot.reserved_contracts += max(0, allocation.contracts - consumed)
                elif consumed != (released_consumed or {}).get((group_id, lot.lot_id), 0):
                    result.reasons.add("EXECUTION_AFTER_ALLOCATION_RELEASE")
    by_contract = {}
    for lot in result.lots.values():
        if max(lot.open_contracts, lot.closed_contracts, lot.reserved_contracts, abs(lot.signed_remaining)) > 2**53 - 1:
            result.reasons.add("OWNERSHIP_QUANTITY_RANGE")
        available = lot.open_contracts - lot.closed_contracts
        if available < 0:
            result.reasons.add("OWNED_LOT_OVERCLOSED")
        if lot.reserved_contracts > max(0, available):
            result.reasons.add("CLOSE_RESERVATION_DEFICIT")
        if lot.signed_remaining:
            by_contract.setdefault(lot.contract_id, []).append(lot)
    for lots in by_contract.values():
        if any(a.basket_id != b.basket_id and a.signed_remaining * b.signed_remaining < 0 for a in lots for b in lots):
            result.reasons.add("CROSS_BASKET_OPPOSITE_EXPOSURE")
    return result
