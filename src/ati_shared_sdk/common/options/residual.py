"""Choose owned exit quantities without adding or repairing opening exposure."""

from .economics import split_inventory
from .errors import require
from .models import EconomicLeg
from .semantics import structure_family


def execution_structure(legs, *, closing=False):
    wire = [leg.model_dump(mode="json") for leg in legs]
    if closing and len(wire) == 1:
        # The single-option route is also used to buy back an owned short.
        # This does not admit a naked short opening structure.
        wire[0]["ratio"] = 1
    return structure_family(wire)


def close_selection(details, *, residual=False):
    spec = details.spec
    actual = {leg.leg_id: leg.signed_contracts for leg in details.session.actual_legs}
    inventory = split_inventory(spec.legs, actual)
    if not residual:
        require(not inventory.residual and inventory.matched_groups > 0,
                "RESIDUAL_RECONCILIATION_REQUIRED", "Normal closes require actual matched groups.")
        return list(spec.legs), min(inventory.matched_groups, details.requested_groups or inventory.matched_groups), "CLOSE"
    require(any(actual.values()), "REPLACEMENT_NOT_REQUIRED", "No remaining owned position needs reduction.")
    require(all(actual.get(leg.leg_id, 0) * leg.ratio >= 0 for leg in spec.legs),
            "CLOSE_OWNERSHIP_CONFLICT", "Residual direction differs from its original owned leg.")
    if inventory.matched_groups:
        return list(spec.legs), inventory.matched_groups, "CLOSE"
    # All shorts precede longs. Further intake independently checks protection.
    selected = sorted((leg for leg in spec.legs if actual.get(leg.leg_id)),
        key=lambda leg: (actual[leg.leg_id] > 0, leg.leg_id))[0]
    wire = selected.model_dump(mode="json")
    wire["ratio"] = 1 if actual[selected.leg_id] > 0 else -1
    return [EconomicLeg.model_validate(wire)], min(abs(actual[selected.leg_id]), spec.groups), "REDUCE_RESIDUAL"
