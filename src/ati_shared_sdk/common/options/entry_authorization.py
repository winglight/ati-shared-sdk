"""Exact opening authority retained by Risk before Orders may claim it."""

from decimal import localcontext
from datetime import timedelta

from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability
from pydantic import Field, model_serializer

from .account_evidence import EvidenceModel, Hash, account_key
from .canonical import decimal_value, digest, utc_datetime
from .economics import quote_value
from .schedule import within_entry_window
from .errors import require
from .market import OptionMarketEvidence
from .models import OptionOrderGroupCommand
from .semantics import structure_family, validate_command_for_spec, execution_status_available
from .entry_risk import OptionEntryEvidence


def option_reservation_id(target, command_id):
    # The Risk command owns this deterministic identity. Its final order can
    # include the reservation ID before the atomic prepare transaction.
    return "reservation-" + digest([account_key(target), "OPTIONS", command_id])


class ProtectionEntryAuthorization(EvidenceModel):
    command: OptionOrderGroupCommand
    claim_hash: Hash
    market: OptionMarketEvidence
    risk_evidence: OptionEntryEvidence | None = None

    @model_serializer(mode="wrap")
    def preserve_internal_preparation(self, handler):
        wire = handler(self)
        if self.risk_evidence is None:
            wire.pop("risk_evidence", None)
        return wire

    def check(self, spec, now):
        command, market = self.command, self.market
        group = command.order_group
        terms = self.risk_evidence.request.replacement if self.risk_evidence is not None else None
        quote_checked_at = now
        if self.risk_evidence is not None:
            evidence = self.risk_evidence
            request = evidence.request
            require(request.assessment_phase=="ENTRY","PLAN_REVIEW_READ_ONLY",
                "Plan-only assessment cannot authorize an opening command.")
            if request.model_policy is not None:
                require(group.signed_limit==evidence.metrics.signed_entry_price,"MODEL_CALCULATION_CHANGED",
                    "Opening must use the exact independently calculated model limit.")
            require(request.spec == spec and evidence.market == market
                    and (request.context, request.command_id, request.round_id, request.order_group_id, request.intent_id) ==
                    (group.execution_target, group.command_id, group.round_id, group.order_group_id, group.intent_id)
                    and utc_datetime(command.expires_at) <= utc_datetime(evidence.evaluated_at) + timedelta(seconds=30),
                    "ENTRY_COMMAND_MISMATCH", "Opening differs from its retained Risk evaluation or validity.")
            quote_checked_at = utc_datetime(evidence.evaluated_at)
        validate_command_for_spec(command.model_dump(mode="json"), spec.model_dump(mode="json"))
        require(group.action == "OPEN" and command.bindings == spec.bindings and group.groups == (terms.remaining_groups if terms else spec.groups)
                and group.time_in_force == spec.order_policy.time_in_force,
                "ENTRY_COMMAND_MISMATCH", "Opening must use the exact confirmed plan and bindings.")
        require(within_entry_window(spec, now)
                and now < utc_datetime(command.expires_at)
                and quote_checked_at < utc_datetime(market.expires_at),
                "ENTRY_WINDOW_CLOSED", "Opening command, quote or confirmed entry window expired.")
        require(market.query.context == group.execution_target and market.query.legs == spec.legs
                and market.query.bindings == spec.bindings and market.query.purpose == "ENTRY"
                and market.executable and command.quote_snapshot_hash == market.snapshot_hash
                and utc_datetime(market.observed_at) <= now and market.execution_shape is not None,
                "ENTRY_QUOTE_INVALID", "Opening needs its exact executable entry snapshot.")
        shape = option_from_payload(OptionShapeCapability, market.execution_shape)
        require(shape.structure == structure_family([leg.model_dump(mode="json") for leg in spec.legs])
                and shape.route == "NATIVE" and execution_status_available(shape.capability.status, group.execution_target)
                and execution_status_available(market.capability_status, group.execution_target) and shape.net_tick is not None
                and len(spec.legs) <= shape.max_legs and all(abs(leg.ratio) <= shape.max_ratio for leg in spec.legs)
                and (len(spec.legs) == 1 or shape.native_combo),
                "NATIVE_OPERATION_UNAVAILABLE", "This account needs a supported native opening shape.")
        value = quote_value(spec.legs, market.quotes, now=quote_checked_at, purpose="ENTRY",
            max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
            allowed_sources=frozenset({(group.execution_target.broker, market.feed)}), execution_target=group.execution_target)
        require(value.value is not None and not value.reasons, "ENTRY_QUOTE_INVALID", "Entry quotes are no longer executable.")
        with localcontext() as context:
            context.prec = 160
            limit = decimal_value(group.signed_limit)
            require((terms is None or group.signed_limit == terms.signed_limit)
                    and (self.risk_evidence is not None and self.risk_evidence.request.model_policy is None or value.value <= limit)
                    and limit <= decimal_value(spec.order_policy.entry_signed_limit)
                        + (decimal_value(spec.order_policy.max_adverse_slippage) if terms else 0)
                    and limit % decimal_value(shape.net_tick) == 0 and (limit != 0 or shape.zero_net_price),
                    "PRICE_POLICY_EXCEEDED", "Opening limit violates the current quote, tick or confirmed policy.")


class OptionEntryClaim(EvidenceModel):
    command: OptionOrderGroupCommand
    expected_version: int = Field(ge=1, le=2**53 - 1)
