"""Read-only owned position and round cash valuation; no broker account totals."""
from decimal import Decimal, localcontext

from .canonical import decimal_string, decimal_value as D, utc_string
from .contract import content_hash
from .economics import quote_value, split_inventory
from .errors import OptionDomainError, require
from .ledger import project_cashflows
from .ownership import owned_lot_id


def position_value(spec, evidence, quotes, *, now, feed):
    protection, query = evidence.protection, evidence.protection.query
    require(query.context == spec.execution_target and query.basket_id == spec.basket_id and
            query.plan_hash == content_hash("OptionExecutionSpec", spec.model_dump(mode="json")),
            "POSITION_SCOPE_CHANGED", "Owned valuation differs from its frozen plan.")
    legs = {leg.leg_id: leg for leg in spec.legs}
    actual = {identity: 0 for identity in legs}
    reserved = dict(actual)
    for lot in protection.lots:
        require(lot.leg_id in legs and lot.contract_id == legs[lot.leg_id].contract.contract_id,
                "POSITION_SCOPE_CHANGED", "Owned lot differs from the frozen leg.")
        actual[lot.leg_id] += lot.signed_remaining_contracts
        reserved[lot.leg_id] += lot.reserved_close_contracts
    inventory = split_inventory(spec.legs, actual)
    actions = {item.order_group.order_group_id: item.order_group.action for item in protection.groups}
    require(all(fill.leg_id in legs and fill.contract_id == legs[fill.leg_id].contract.contract_id and
        fill.multiplier == legs[fill.leg_id].contract.multiplier and fill.source == query.context.broker
        for fill in evidence.fills), "POSITION_SCOPE_CHANGED", "Execution economics differ from the frozen owned leg.")
    cash = project_cashflows(evidence.fills, evidence.fee_revisions, group_actions=actions)
    by_lot = {owned_lot_id(query.context, fill.fill_id): fill for fill in evidence.fills
              if actions[fill.order_group_id] == "OPEN"}
    quotes = tuple(quotes)
    prices = {quote.contract_id: quote for quote in quotes}
    priced = quote_value(spec.legs, quotes, now=now, purpose="LIQUIDATION",
        max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
        allowed_sources=frozenset({(query.context.broker, feed)}), actual=actual, execution_target=query.context)
    reasons = list(protection.ownership.quality_reasons)
    if not protection.ownership.complete:
        reasons.append("OWNERSHIP_INCOMPLETE")
    by_contract = {leg.contract.contract_id: actual[leg.leg_id] for leg in spec.legs}
    if {key: value for key, value in cash.quantities.items() if value} != {key: value for key, value in by_contract.items() if value}:
        reasons.append("LIFECYCLE_OR_QUANTITY_REVIEW_REQUIRED")
    with localcontext() as context:
        context.prec = 160
        basis = {identity: Decimal(0) for identity in legs}
        basis_known = {identity: True for identity in legs}
        for lot in protection.lots:
            quantity = lot.signed_remaining_contracts
            if not quantity:
                continue
            fill = by_lot.get(lot.lot_id)
            direction = 1 if fill is not None and fill.side == "BUY" else -1
            if fill is None or fill.is_bust or fill.contract_id != lot.contract_id or fill.leg_id != lot.leg_id or quantity * direction <= 0 or abs(quantity) > fill.contracts:
                basis_known[lot.leg_id] = False
            else:
                basis[lot.leg_id] += quantity * fill.multiplier * D(fill.price)
        total_basis = sum(basis.values()) if all(basis_known.values()) else None
        liquidation = priced.value * spec.legs[0].contract.multiplier if priced.value is not None and not reasons else None
        gross = cash.entry_cashflow + cash.exit_cashflow + liquidation if liquidation is not None else None
        net = cash.net_cashflow + liquidation if liquidation is not None and cash.net_cashflow is not None else None
        unrealized = liquidation - total_basis if liquidation is not None and total_basis is not None else None
        realized = cash.entry_cashflow + cash.exit_cashflow + total_basis if total_basis is not None and not reasons else None
        if not cash.fill_count:
            gross = net = unrealized = realized = None
        positions = []
        for leg in spec.legs:
            identity, quote = leg.leg_id, prices.get(leg.contract.contract_id)
            average = None
            if actual[identity] and basis_known[identity]:
                try:
                    average = decimal_string(basis[identity] / actual[identity] / leg.contract.multiplier)
                except OptionDomainError:
                    pass  # Exact cash remains known; a recurring average is not rounded.
            positions.append(dict(leg_id=identity, contract_id=leg.contract.contract_id,
                signed_contracts=actual[identity], reserved_close_contracts=reserved[identity],
                entry_average=average, remaining_basis_cash=decimal_string(basis[identity]) if basis_known[identity] else None,
                bid=quote.bid if quote else None, ask=quote.ask if quote else None, quote_as_of=quote.as_of if quote else None))
        wire = lambda value: decimal_string(value) if value is not None else None
        return dict(positions=positions, matched_groups=inventory.matched_groups, residual=inventory.residual,
            ownership_complete=protection.ownership.complete, ownership_as_of=protection.ownership.as_of,
            orders_checkpoint=protection.checkpoint, financial_sequence=protection.financial_sequence,
            raw_sequence=protection.raw_sequence, liquidation_cash=wire(liquidation),
            unrealized_gross_cash=wire(unrealized), realized_gross_cash=wire(realized),
            round_gross_cash=wire(gross), round_net_cash=wire(net), fees_cash=wire(cash.fees_cash),
            fees_final=cash.fees_final, missing_fee_count=len(cash.missing_fee_fill_ids),
            fill_count=cash.fill_count,
            quote_as_of=utc_string(priced.as_of) if priced.as_of else None,
            quality_reasons=sorted(set(reasons + list(priced.reasons) + ([] if total_basis is not None else ["COST_BASIS_REVIEW_REQUIRED"]))),
            warnings=list(priced.warnings), display_only=True)
