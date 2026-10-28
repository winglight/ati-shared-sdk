"""Restricted PAPER paid-long funding model from retained native observations.

The native fee maxima describe the exact hypothetical orders observed now.
Multiplying them by the frozen attempt limits is an explicit PAPER reserve
model, not a broker guarantee of future fees or a PAPER/LIVE certificate.
This module has no I/O and cannot create broker submission authority.
"""

from datetime import timedelta
from decimal import localcontext
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import ValidationError, model_validator
from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import OptionExecutionRequest, OrderPreview, option_from_payload

from .account_evidence import EvidenceModel
from .canonical import decimal_string, decimal_value as D, digest, utc_datetime, utc_string
from .contract import content_hash
from .errors import OptionDomainError, require
from .market_calendar import OptionMarketCalendarEvidence
from .market_reads import market_scope
from .models import OptionExecutionSpec
from .schedule import entry_day, entry_window
from .semantics import structure_family
from ..broker.options_validation import scope_of, validate_read_response

PAPER_MODEL_VERSION = "ibkr-paper-paid-long-1.0.0"
PAPER_MODEL_POLICY_ID = "ibkr-paper-paid-long"
PAPER_MODEL_TTL_SECONDS = 30
SUPPORTED_LONG_STRUCTURES = frozenset({"LONG_CALL", "LONG_PUT", "LONG_STRADDLE", "LONG_STRANGLE"})


def validate_paper_model_scope(spec, *, now):
    """Reject unsupported scope before Risk performs any broker I/O."""
    spec = OptionExecutionSpec.model_validate(spec.model_dump(mode="json") if hasattr(spec, "model_dump") else spec)
    target = spec.execution_target
    require(target.broker == "IBKR" and target.environment == "PAPER",
            "PAPER_MODEL_SCOPE_UNSUPPORTED", "The paid-long model is restricted to IBKR PAPER.")
    family = structure_family([leg.model_dump(mode="json") for leg in spec.legs])
    day = entry_day(spec, now, review=True)
    require(family in SUPPORTED_LONG_STRUCTURES and all(leg.ratio == 1 for leg in spec.legs)
            and all(leg.contract.underlying in {"SPY", "QQQ"} and leg.contract.currency == "USD"
                    and leg.contract.multiplier == 100 and leg.contract.deliverable_id == "STANDARD_100_SHARES"
                    and leg.contract.exercise_style == "AMERICAN" and leg.contract.settlement == "PHYSICAL"
                    and leg.contract.expiry > day for leg in spec.legs),
            "PAPER_MODEL_STRUCTURE_UNSUPPORTED", "Only standard non-expiring-today BUY-only long structures are modeled.")
    require(day == now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
            and spec.exit_policy.overnight == "DENY"
            and utc_datetime(spec.exit_policy.due_at).astimezone(ZoneInfo("America/New_York")).date().isoformat() == day,
            "PAPER_MODEL_WINDOW_UNSUPPORTED", "The paid-long model covers only the current intraday holding window.")
    scenario = spec.valuation_scenario
    require(spec.algorithm_versions.entry != "option-entry-model-1.0.0"
            and (scenario is None or scenario.algorithm == "quote" and not scenario.opinion_enabled)
            and not spec.order_policy.normal_leg_fallback
            and spec.exit_policy.profit_gate is None
            and D(spec.order_policy.entry_signed_limit) > 0 and D(spec.exit_policy.initial_stop_value) > 0,
            "PAPER_MODEL_PRICING_UNSUPPORTED", "The paid-long model requires fixed positive native limits without model pricing or leg fallback.")
    return spec


def _native(payload, cls):
    try:
        return option_from_payload(cls, payload)
    except BrokerContractError as exc:
        raise OptionDomainError("PAPER_MODEL_NATIVE_INVALID", "Native cost evidence must preserve its strict broker DTO.") from exc


def _payload(value):
    if type(value) is dict:
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return dataclass_to_payload(value)


def validate_paper_model_calendar(spec, calendar, *, now):
    """Reject an unsupported native holding window before any what-if request."""
    spec = validate_paper_model_scope(spec, now=now)
    calendar = OptionMarketCalendarEvidence.model_validate(_payload(calendar))
    require(calendar.query.context == spec.execution_target and calendar.query.legs == spec.legs
            and calendar.query.bindings == spec.bindings and calendar.query.trade_date == entry_day(spec, now, review=True)
            and not calendar.reason_codes and calendar.due_at is not None and calendar.entry_deadline is not None,
            "PAPER_MODEL_CALENDAR_INVALID", "The paid-long holding window requires its exact native calendar.")
    require(utc_datetime(calendar.calendar["observed_at"]) <= now < utc_datetime(calendar.expires_at)
            and now < utc_datetime(calendar.entry_deadline)
            and utc_datetime(spec.exit_policy.due_at) <= utc_datetime(calendar.due_at)
            and all(utc_datetime(spec.exit_policy.due_at) < min(utc_datetime(row["session_close_at"]),
                utc_datetime(row["broker_close_cutoff_at"])) for row in calendar.calendar["sessions"]),
            "PAPER_MODEL_CALENDAR_INVALID", "The holding window must end before the current native closing cutoff.")
    return calendar


class PaperEntryModelEvidence(EvidenceModel):
    model_version: Literal["ibkr-paper-paid-long-1.0.0"] = PAPER_MODEL_VERSION
    funding_basis: Literal["FULLY_PAID_LONG_PREMIUM"] = "FULLY_PAID_LONG_PREMIUM"
    fee_basis: Literal["NATIVE_EXACT_ORDER_MAX_TIMES_FROZEN_ATTEMPTS"] = "NATIVE_EXACT_ORDER_MAX_TIMES_FROZEN_ATTEMPTS"
    coverage: Literal["PAPER_RESERVE_MODEL_NOT_FUTURE_FEE_GUARANTEE"] = "PAPER_RESERVE_MODEL_NOT_FUTURE_FEE_GUARANTEE"
    assignment_basis: Literal["NO_SHORTS_AND_NO_EXPIRY_IN_HOLDING_WINDOW"] = "NO_SHORTS_AND_NO_EXPIRY_IN_HOLDING_WINDOW"
    spec: OptionExecutionSpec
    calendar: OptionMarketCalendarEvidence
    opening_request: dict
    opening_preview: dict
    closing_request: dict
    closing_preview: dict

    def replay(self):
        opening = _native(self.opening_request, OptionExecutionRequest)
        closing = _native(self.closing_request, OptionExecutionRequest)
        previews = [_native(self.opening_preview, OrderPreview), _native(self.closing_preview, OrderPreview)]
        observed = [utc_datetime(preview.observed_at) for preview in previews]
        # The proof cannot exist before both observations were acquired, while
        # its freshness deadline remains bounded by the older source.
        oldest = min(observed)
        as_of = max(observed)
        spec = validate_paper_model_scope(self.spec, now=as_of)
        scope = market_scope(spec.execution_target)
        plan_hash = content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
        with localcontext() as context:
            context.prec = 160
            ceiling = D(spec.order_policy.entry_signed_limit) + D(spec.order_policy.max_adverse_slippage)
        expected_prices = [ceiling, D(spec.exit_policy.initial_stop_value).copy_negate()]
        by_id = {binding.leg_id: binding for binding in spec.bindings}
        fee_maxima = []
        for index, (request, preview) in enumerate(zip((opening, closing), previews)):
            require(scope_of(request) == scope and request.plan_hash == plan_hash
                    and request.groups == spec.groups and request.order_type == "LMT" and request.tif == "DAY"
                    and request.max_slippage == "0" and D(request.signed_limit) == expected_prices[index]
                    and request.authorization_ref == "BROKER_PREVIEW_NO_EXECUTION_AUTHORITY",
                    "PAPER_MODEL_ORDER_MISMATCH", "Native what-if differs from the frozen modeled order.")
            require(len(request.legs) == len(spec.legs), "PAPER_MODEL_ORDER_MISMATCH", "Native what-if changed the leg vector.")
            for native, leg in zip(request.legs, spec.legs):
                binding = by_id[leg.leg_id]
                require(native.leg_id == leg.leg_id and native.ratio == 1
                        and native.side == ("BUY" if index == 0 else "SELL")
                        and native.position_effect == ("OPEN" if index == 0 else "CLOSE")
                        and native.binding.adapter_id == "ibkr_paper"
                        and native.binding.canonical_id == leg.contract.contract_id
                        and native.binding.broker_contract_id == binding.provider_contract_id
                        and native.binding.local_symbol == binding.local_symbol
                        and native.binding.exchange == binding.exchange == "SMART",
                        "PAPER_MODEL_ORDER_MISMATCH", "Native what-if changed a qualified contract or direction.")
            validate_read_response(request, preview, adapter_id="ibkr_paper")
            costs = getattr(preview, "native_costs", None)
            require(preview.source == "BROKER_WHAT_IF" and costs is not None
                    and costs.scope == scope and costs.observed_at == preview.observed_at
                    and costs.coverage == "EXACT_WHAT_IF_ORDER_ONLY"
                    and costs.currency == preview.currency == "USD" and costs.max_cash is not None,
                    "PAPER_MODEL_NATIVE_FEE_MAX_UNAVAILABLE", "Both exact native USD fee maxima are required; point estimates are not maxima.")
            try:
                costs.require_request(request)
            except BrokerContractError as exc:
                raise OptionDomainError("PAPER_MODEL_ORDER_MISMATCH", "Native fee proof belongs to another exact request.") from exc
            require(utc_datetime(request.valid_until) > observed[index]
                    and all(utc_datetime(leg.binding.qualified_at) <= observed[index] for leg in request.legs),
                    "PAPER_MODEL_NATIVE_INVALID", "Native cost observation used expired or future qualification evidence.")
            fee_maxima.append(D(costs.max_cash))
        require(opening.command_id != closing.command_id and opening.client_order_id != closing.client_order_id
                and tuple(leg.binding for leg in opening.legs) == tuple(leg.binding for leg in closing.legs),
                "PAPER_MODEL_ORDER_MISMATCH", "Opening and closing observations must be distinct requests for the same contracts.")
        calendar = validate_paper_model_calendar(spec, self.calendar, now=max(observed))
        expiry = min(oldest + timedelta(seconds=PAPER_MODEL_TTL_SECONDS),
                     utc_datetime(calendar.expires_at), utc_datetime(calendar.entry_deadline),
                     entry_window(spec, calendar.query.trade_date)[1],
                     *(utc_datetime(request.valid_until) for request in (opening, closing)))
        require(max(observed) < expiry, "PAPER_MODEL_EVIDENCE_EXPIRED", "Native fee observations do not share a current validity window.")
        with localcontext() as context:
            context.prec = 160
            opening_fee, closing_one_fee = fee_maxima
            closing_fee = closing_one_fee * spec.order_policy.max_attempts
            total_fees = opening_fee * spec.order_policy.max_attempts + closing_fee
            premium = ceiling * spec.groups * 100
            funded = premium + total_fees
            # None remains None in the retained native preview. The paid-long
            # premium model is independently defined, not a fabricated margin.
            native_margin = previews[0].required_buying_power_cash
            bp = funded if native_margin is None else max(funded, D(native_margin))
        return dict(context=spec.execution_target, plan_hash=plan_hash, policy_id=PAPER_MODEL_POLICY_ID,
                    revision=1, source_ref="paper-model-" + digest(self.model_dump(mode="json")),
                    method="PAPER_MODEL_ESTIMATE", certification=None,
                    required_cash_bound=decimal_string(funded), required_buying_power_bound=decimal_string(bp),
                    incremental_risk_cash_bound=decimal_string(funded), assignment_cash_requirement="0",
                    opening_fee_cash=decimal_string(opening_fee), closing_fee_cash=decimal_string(closing_fee),
                    as_of=utc_string(as_of), expires_at=utc_string(expiry))

    @model_validator(mode="after")
    def checked(self):
        self.replay()
        return self


def build_paper_entry_policy(spec, opening_request, opening_preview, closing_request, closing_preview, calendar, *, now):
    """Build immutable model evidence; callers own authenticated source acquisition."""
    from .entry_risk import OptionEntryPolicyEvidence
    checked = validate_paper_model_scope(spec, now=now)
    try:
        proof = PaperEntryModelEvidence(spec=checked, calendar=_payload(calendar),
            opening_request=_payload(opening_request), opening_preview=_payload(opening_preview),
            closing_request=_payload(closing_request), closing_preview=_payload(closing_preview))
    except ValidationError as exc:
        # The entry service handles domain rejections. Do not hide a precise
        # missing-native-field reason in Pydantic's generic wrapper/HTTP 500.
        for error in exc.errors():
            original = error.get("ctx", {}).get("error")
            if isinstance(original, OptionDomainError):
                raise original from exc
        raise OptionDomainError("PAPER_MODEL_NATIVE_INVALID", "Native model provenance is structurally invalid.") from exc
    values = proof.replay()
    require(utc_datetime(values["as_of"]) <= now < utc_datetime(values["expires_at"]),
            "PAPER_MODEL_EVIDENCE_EXPIRED", "Native fee model evidence is no longer current.")
    return OptionEntryPolicyEvidence(**values, paper_model=proof)
