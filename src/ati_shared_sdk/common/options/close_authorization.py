"""Construct owned exits from Guardian authority and reconciled quantities."""

from datetime import timedelta
from decimal import localcontext

from pydantic import model_validator, model_serializer

from .account_evidence import EvidenceModel, Identifier, Hash
from .canonical import decimal_string, decimal_value, utc_datetime, utc_string
from .contract import content_hash
from .economics import quote_boundary_limit, quote_value
from .errors import require
from .models import ClosePermit, OptionOrderGroupCommand
from .semantics import validate_command_for_spec, execution_status_available
from .market import OptionMarketEvidence
from .residual import close_selection, execution_structure


class ProtectionCloseAuthorization(EvidenceModel):
    command: OptionOrderGroupCommand
    permit: ClosePermit
    guardian_instance_id: Identifier
    replaces_group_id: Identifier | None = None
    reconciliation_hash: Hash | None = None
    market: OptionMarketEvidence | None = None

    @model_serializer(mode="wrap")
    def preserve_earlier_wire(self, handler):
        wire = handler(self)
        if self.replaces_group_id is None:
            wire.pop("replaces_group_id", None)
            wire.pop("reconciliation_hash", None)
        if self.market is None:
            wire.pop("market", None)
        return wire

    @model_validator(mode="after")
    def exact_command(self):
        group, permit = self.command.order_group, self.permit
        require((self.replaces_group_id is None) == (self.reconciliation_hash is None)
                and self.replaces_group_id != group.order_group_id, "REPLACEMENT_SCOPE_CONFLICT", "Replacement needs a distinct prior group and its reconciliation proof.")
        require(group.action != "OPEN" and
            (group.close_permit_id, group.protection_session_id, group.round_id, group.order_group_id,
             group.guardian_epoch, group.execution_target, self.command.closing_lot_allocations, self.command.payload_hash) ==
            (permit.permit_id, permit.protection_session_id, permit.round_id, permit.order_group_id,
             permit.guardian_epoch, permit.execution_target, permit.closing_lot_allocations, permit.payload_hash)
            and utc_datetime(permit.expires_at) <= utc_datetime(self.command.expires_at),
            "CLOSE_PERMIT_MISMATCH", "Close authority must bind its exact command and expiry.")
        return self


def allocate_closing_lots(legs, groups, lots):
    allocations = []
    ordered = sorted(lots, key=lambda item: item.lot_id)
    for leg in legs:
        remaining = groups * abs(leg.ratio)
        for lot in ordered:
            if lot.leg_id != leg.leg_id:
                continue
            require(lot.signed_remaining_contracts * leg.ratio >= 0, "CLOSE_OWNERSHIP_CONFLICT", "A lot has the wrong original direction.")
            take = min(remaining, abs(lot.signed_remaining_contracts) - lot.reserved_close_contracts)
            require(take >= 0, "CLOSE_OWNERSHIP_CONFLICT", "A lot has more reserved than owned quantity.")
            if take:
                allocations.append(dict(lot_id=lot.lot_id, leg_id=leg.leg_id, contracts=take))
                remaining -= take
        require(remaining == 0, "CLOSE_QUANTITY_EXCEEDED", "The close exceeds unreserved owned quantities.")
    return allocations


def build_close_authorization(details, *, now, group_id, command_id, permit_id, market_override=None,
                              quote_bound_handoff=False, renew_dispatch_quote=None):
    """Normal closes or a proven next step of residual liquidation."""
    from algo_trader_broker_sdk.options import option_from_payload
    from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability

    spec, state = details.spec, details.session
    orders, market = details.orders_evidence, details.market_evidence
    replacement = details.replacement_receipt
    if replacement is not None and replacement.request.purpose == "OPEN_REPLACE":
        replacement = None
    previous_id = replacement.request.order_group_id if replacement is not None else None
    residual = (replacement is not None and replacement.request.purpose == "FLATTEN") or (details.recovery is not None and details.residual_exit)
    market = market_override or market
    legs, groups, action = close_selection(details, residual=residual)
    bindings = [binding for binding in spec.bindings if binding.leg_id in {leg.leg_id for leg in legs}]
    require(details.active_close_intent_id is not None and state.active_close_group_id in {None, previous_id},
            "ACTIVE_CLOSE_EXISTS", "A pending intent without an active close group is required.")
    require(orders is not None, "ORDERS_EVIDENCE_UNAVAILABLE", "Closing needs the original Orders groups and lots.")
    unresolved = set(orders.ownership.unresolved_order_refs)
    require(all(item.order_group.status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"} for item in orders.groups)
            and not any((item.active_close and item.order_group.order_group_id != previous_id) or item.progress_reasons
                or item.order_group.order_group_id in unresolved for item in orders.groups),
            "ORDER_RECONCILIATION_REQUIRED", "Prior orders must be reconciled before another close.")
    require(sum(item.dispatch_attempted for item in orders.groups if item.order_group.intent_id == details.active_close_intent_id)
            < spec.order_policy.max_attempts, "MAX_ORDER_ATTEMPTS", "The exit intent exhausted its confirmed native attempt limit.")
    from .protection import protection_quotes_in_order, require_current_round_orders
    require_current_round_orders(orders, now=now)
    if replacement is not None:
        require(replacement.orders.query == orders.query and (residual or replacement.previous_group.intent_id == details.active_close_intent_id)
                and replacement.orders.lots == orders.lots
                and replacement.orders.opening_fills == orders.opening_fills,
                "REPLACEMENT_EVIDENCE_CHANGED", "Replacement must use the current reconciled financial quantities.")
        if not residual:
            groups = min(groups, replacement.remaining_groups)
        require(groups > 0, "REPLACEMENT_NOT_REQUIRED", "No original closing quantity remains to replace.")
    require(market is not None and market.executable and utc_datetime(market.observed_at) <= now < utc_datetime(market.expires_at)
            and market.query.context == state.execution_target and market.query.legs == legs and market.query.bindings == bindings,
            "EXIT_BLOCKED_PRICE", "Closing needs a fresh executable snapshot for the frozen legs.")
    require(protection_quotes_in_order(details, market.quotes), "EXIT_BLOCKED_PRICE",
            "Closing needs quotes at least as recent as the last priced observation for each leg.")
    require(market.execution_shape is not None, "NATIVE_OPERATION_UNAVAILABLE", "Closing needs a supported native execution shape.")
    shape = option_from_payload(OptionShapeCapability, market.execution_shape)
    require(shape.structure == execution_structure(legs, closing=True) and shape.route == "NATIVE"
            and execution_status_available(shape.capability.status, state.execution_target) and shape.net_tick is not None
            and len(legs) <= shape.max_legs and all(abs(leg.ratio) <= shape.max_ratio for leg in legs)
            and (len(legs) == 1 or shape.native_combo), "NATIVE_OPERATION_UNAVAILABLE", "The native shape cannot execute this close.")
    value = quote_value(legs, market.quotes, now=now, purpose="CLOSE",
        max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
        allowed_sources=frozenset({(state.execution_target.broker, market.feed)}), execution_target=state.execution_target)
    require(value.value is not None and not value.reasons, "EXIT_BLOCKED_PRICE",
            "Closing needs an executable quote on the closing side of each leg.")
    with localcontext() as context:
        context.prec = 160
        limit = quote_boundary_limit(decimal_string(-value.value), adverse_buffer=spec.exit_policy.max_exit_slippage,
            certified_net_tick=shape.net_tick)
    if (limit == 0 and not shape.zero_net_price and len(legs) > 1 and shape.native_combo
            and (replacement is None or replacement.reprice_request is None)):
        # A BUY BAG's signed limit is a maximum debit: negative means credit.
        # Zero is not routable on this certified shape. Use one *favorable*
        # native tick, never invent a debit allowance or split protective legs.
        # This passive limit still needs a real counterparty; it is no fill.
        limit = -decimal_value(shape.net_tick)
    if replacement is not None and replacement.reprice_request is not None:
        previous_legs = {(leg.leg_id,leg.ratio_qty) for leg in replacement.previous_group.legs}
        if previous_legs == {(leg.leg_id,abs(leg.ratio)) for leg in legs}:
            requested = decimal_value(replacement.reprice_request.new_signed_limit)
            require(requested % decimal_value(shape.net_tick) == 0,
                    "PRICE_POLICY_EXCEEDED", "Requested replacement price is off the native tick.")
            limit = min(requested, limit)
    require(limit != 0 or shape.zero_net_price, "ZERO_NET_PRICE_UNSUPPORTED", "The route does not accept zero net limits.")
    allocations = allocate_closing_lots(legs, groups, orders.lots)
    expiry = min(now + timedelta(seconds=10), utc_datetime(state.lease_expires_at))
    # A normal close fixes its net limit using the current quote above. The
    # resulting send deadline follows the writer, while Orders rechecks the
    # reserved lots. The emergency path retains its shorter evidence window.
    # The legacy keyword is still accepted by services using a shared SDK
    # checkout while Risk and Broker Runner are being updated.
    if quote_bound_handoff or renew_dispatch_quote is False:
        expiry = min(expiry, utc_datetime(market.expires_at), utc_datetime(orders.ownership.as_of) + timedelta(seconds=5))
    group = dict(order_group_id=group_id, intent_id=details.active_close_intent_id, command_id=command_id,
        basket_id=spec.basket_id, round_id=state.round_id, plan_hash=state.plan_hash,
        execution_target=state.execution_target.model_dump(mode="json"), action=action, groups=groups,
        legs=[dict(leg_id=leg.leg_id, contract_id=leg.contract.contract_id, ratio_qty=abs(leg.ratio),
            side="SELL" if leg.ratio > 0 else "BUY", position_intent="SELL_TO_CLOSE" if leg.ratio > 0 else "BUY_TO_CLOSE") for leg in legs],
        signed_limit=decimal_string(limit), time_in_force="DAY", reservation_id=None,
        protection_session_id=state.protection_session_id, guardian_epoch=state.guardian_epoch,
        close_permit_id=permit_id, status="PENDING")
    wire = dict(order_group=group, bindings=[binding.model_dump(mode="json") for binding in bindings],
        quote_snapshot_hash=market.snapshot_hash, expires_at=utc_string(expiry), closing_lot_allocations=allocations,
        payload_hash="0" * 64)
    wire["payload_hash"] = content_hash("OptionOrderGroupCommand", wire)
    command = OptionOrderGroupCommand.model_validate(wire)
    validate_command_for_spec(wire, spec.model_dump(mode="json"))
    permit = ClosePermit(permit_id=permit_id, protection_session_id=state.protection_session_id, round_id=state.round_id,
        order_group_id=group_id, guardian_epoch=state.guardian_epoch, execution_target=state.execution_target,
        closing_lot_allocations=command.closing_lot_allocations, payload_hash=command.payload_hash, expires_at=utc_string(expiry))
    return ProtectionCloseAuthorization(command=command, permit=permit, guardian_instance_id=state.guardian_owner,
        replaces_group_id=previous_id, reconciliation_hash=replacement.receipt_hash if replacement is not None else None,
        market=market_override)
