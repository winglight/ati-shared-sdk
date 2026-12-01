"""Native OPEN funding with broker-reported costs, never future fee guarantees.

No reverse CLOSE what-if or local fee schedule participates in this proof.
An unknown broker fee stays None. Actual paid commissions belong to the native
fill/fee ledger; the OPEN what-if is only an exact current-order estimate.
"""
from datetime import timedelta
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import ValidationError, model_validator
from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options import OptionExecutionRequest, OrderPreview

from .account_evidence import EvidenceModel
from .canonical import decimal_string as S, decimal_value as D, digest, utc_datetime, utc_string
from .contract import content_hash
from .economics import execution_legs, expiry_risk
from .errors import require, OptionDomainError
from .market_calendar import OptionMarketCalendarEvidence
from .market_reads import market_scope
from .models import OptionExecutionSpec
from .paper_entry_model import _native, _payload
from .premium_income import cash_secured_put_collateral
from .schedule import entry_day, entry_window, matches_holding_window
from .semantics import SUPPORTED_STRUCTURES, structure_family
from ..broker.options_validation import scope_of, validate_read_response

NATIVE_OPEN_METHOD = 'NATIVE_OPEN_BROKER_OBSERVED'


def native_open_handoff_seconds(spec, purpose):
    """Existing fixed-LMT writer handoff; never source acquisition freshness."""
    scenario = spec.valuation_scenario
    fixed = (spec.algorithm_versions.entry != 'option-entry-model-1.0.0'
        and spec.entry_policy.underlying_trigger is None and spec.entry_policy.closed_bar_trigger is None
        and (scenario is None or scenario.algorithm == 'quote' and not scenario.opinion_enabled))
    return 30 if purpose == 'ENTRY' and fixed else 5


class NativeOpenBrokerEvidence(EvidenceModel):
    schema_version: Literal['native-open-broker-observed.v1'] = 'native-open-broker-observed.v1'
    coverage: Literal['GROSS_PRICE_FUNDING_BROKER_OPEN_ESTIMATE_FUTURE_FEES_UNKNOWN'] = 'GROSS_PRICE_FUNDING_BROKER_OPEN_ESTIMATE_FUTURE_FEES_UNKNOWN'
    purpose: Literal['ENTRY', 'PLAN_REVIEW'] = 'ENTRY'
    spec: OptionExecutionSpec
    calendar: OptionMarketCalendarEvidence
    opening_request: dict
    opening_preview: dict

    def replay(self):
        spec, calendar = self.spec, self.calendar
        target = spec.execution_target
        require(target.broker == 'IBKR' and target.environment == 'PAPER',
            'NATIVE_OPEN_SCOPE_UNSUPPORTED', 'This native funding proof covers the current IBKR PAPER adapter.')
        require(structure_family([x.model_dump(mode='json') for x in spec.legs]) in SUPPORTED_STRUCTURES
            and spec.exit_policy.overnight in {'DENY', 'HOLD_TO_DEADLINE'} and not spec.order_policy.normal_leg_fallback,
            'NATIVE_OPEN_SCOPE_UNSUPPORTED', 'Native bounded intraday structures without leg fallback are required.')
        native = _native(self.opening_request, OptionExecutionRequest)
        preview = _native(self.opening_preview, OrderPreview)
        at = utc_datetime(preview.observed_at)
        plan_hash = content_hash('OptionExecutionSpec', spec.model_dump(mode='json'))
        with localcontext() as context:
            context.prec = 160
            ceiling = D(spec.order_policy.entry_signed_limit) + D(spec.order_policy.max_adverse_slippage)
        require(scope_of(native) == market_scope(target) and native.plan_hash == plan_hash
            and native.groups == spec.groups and native.order_type == 'LMT' and native.tif == 'DAY'
            and native.max_slippage == '0' and D(native.signed_limit) == ceiling
            and native.authorization_ref == 'BROKER_PREVIEW_NO_EXECUTION_AUTHORITY',
            'NATIVE_OPEN_ORDER_MISMATCH', 'The exact native OPEN request must cover the confirmed plan and adverse limit.')
        expected = execution_legs(spec.legs, 'OPEN')
        bindings = {b.leg_id: b for b in spec.bindings}
        economic_hashes = {leg.leg_id: digest(leg.contract.model_dump(mode='json')) for leg in spec.legs}
        require(len(native.legs) == len(expected), 'NATIVE_OPEN_ORDER_MISMATCH', 'Native OPEN changed the economic vector.')
        for observed, leg in zip(native.legs, expected):
            binding = bindings[leg.leg_id]
            require(observed.leg_id == leg.leg_id and observed.side == leg.side
                and observed.position_effect == 'OPEN' and observed.ratio == leg.ratio_qty
                and observed.binding.canonical_id == leg.contract_id
                and observed.binding.adapter_id == 'ibkr_paper'
                and observed.binding.account_scope == native.account
                and observed.binding.environment == native.environment
                and observed.binding.broker_contract_id == binding.provider_contract_id
                and observed.binding.local_symbol == binding.local_symbol
                and observed.binding.exchange == binding.exchange
                # metadata_hash pins the economic contract; metadata_version is
                # the broker's independent ContractDetails revision. The latter
                # remains covered by the exact native request/cost hash below.
                and binding.metadata_hash == economic_hashes[leg.leg_id]
                and utc_datetime(observed.binding.qualified_at) <= at
                and utc_datetime(binding.qualified_at) <= at,
                'NATIVE_OPEN_ORDER_MISMATCH', 'Native OPEN must preserve actual qualified contracts, directions and ratios.')
        validate_read_response(native, preview, adapter_id='ibkr_paper')
        require(preview.source == 'BROKER_WHAT_IF' and preview.currency == 'USD'
            and at < utc_datetime(native.valid_until),
            'NATIVE_OPEN_SOURCE_INVALID', 'Funding must originate from an unexpired broker OPEN what-if, not a local estimate.')
        costs = preview.native_costs
        require(costs is not None and costs.observed_at == preview.observed_at and costs.currency in {'', 'USD'},
            'NATIVE_OPEN_SOURCE_INVALID', 'Retain the original request-bound native observation even when all fees are unknown.')
        try:
            costs.require_request(native)
        except BrokerContractError as exc:
            raise OptionDomainError('NATIVE_OPEN_ORDER_MISMATCH', 'Native fees belong to another exact request.') from exc
        require(preview.required_buying_power_cash is not None or all(x.ratio > 0 for x in spec.legs),
            'NATIVE_MARGIN_UNAVAILABLE', 'Every short or spread entry still needs actual native OPEN margin.')
        day = entry_day(spec, at, review=True)
        require(calendar.query.context == target and calendar.query.legs == spec.legs
            and calendar.query.bindings == spec.bindings and calendar.query.trade_date == day
            and not calendar.reason_codes and calendar.entry_deadline is not None and calendar.due_at is not None
            and utc_datetime(calendar.calendar['observed_at']) <= at < utc_datetime(calendar.expires_at)
            and at < utc_datetime(calendar.entry_deadline)
            and matches_holding_window(spec, calendar),
            'NATIVE_OPEN_CALENDAR_INVALID', 'The exact native calendar must cover the confirmed holding window.')
        fee = preview.estimated_fee_cash
        # This scalar is the directly reported current OPEN estimate only. No
        # missing component is replaced with zero or projected to future fills.
        with localcontext() as context:
            context.prec = 160
            payoff = expiry_risk(spec.legs, entry_signed_price=S(ceiling), groups=spec.groups)
            require(not payoff.unbounded and payoff.max_loss_cash is not None,
                'UNBOUNDED_RISK', 'Native permission does not authorize unbounded price exposure.')
            collateral = cash_secured_put_collateral(spec.legs, spec.groups)
            cash = max(Decimal('0'), ceiling * spec.groups * spec.legs[0].contract.multiplier) + collateral
            incremental = payoff.max_loss_cash
            if fee is not None:
                cash += D(fee)
                incremental += D(fee)
            bp = max(D(preview.required_buying_power_cash) if preview.required_buying_power_cash is not None else cash,
                incremental, collateral)
        expires = min(at + timedelta(seconds=native_open_handoff_seconds(spec, self.purpose)), utc_datetime(native.valid_until),
            utc_datetime(calendar.expires_at), utc_datetime(calendar.entry_deadline), entry_window(spec, day)[1])
        require(at < expires, 'EXPOSURE_ESTIMATE_EXPIRED', 'Native OPEN has no shared current validity window.')
        return dict(context=target, plan_hash=plan_hash, policy_id='ibkr-native-open-broker-observed',
            revision=1, source_ref='native-open-'+digest(self.model_dump(mode='json')),
            method=NATIVE_OPEN_METHOD, certification=None, required_cash_bound=S(cash),
            required_buying_power_bound=S(bp), incremental_risk_cash_bound=S(incremental),
            assignment_cash_requirement=S(collateral), opening_fee_cash=fee, closing_fee_cash=None,
            as_of=utc_string(at), expires_at=utc_string(expires))

    @model_validator(mode='after')
    def checked(self):
        self.replay()
        return self


def build_native_open_policy(spec, opening_request, opening_preview, calendar, *, now, purpose='ENTRY'):
    """Retain native sources; this builder performs no I/O or order submission."""
    from .entry_risk import OptionEntryPolicyEvidence
    try:
        proof = NativeOpenBrokerEvidence(spec=_payload(spec), calendar=_payload(calendar), purpose=purpose,
            opening_request=_payload(opening_request), opening_preview=_payload(opening_preview))
        values = proof.replay()
        require(utc_datetime(values['as_of']) <= now < min(utc_datetime(values['expires_at']),
            utc_datetime(values['as_of']) + timedelta(seconds=5)),
            'EXPOSURE_ESTIMATE_EXPIRED', 'The original native OPEN observation is no longer current.')
        return OptionEntryPolicyEvidence(**values, native_open_model=proof)
    except ValidationError as exc:
        for error in exc.errors():
            original = error.get('ctx', {}).get('error')
            if isinstance(original, OptionDomainError):
                raise original from exc
        raise OptionDomainError('NATIVE_OPEN_SOURCE_INVALID', 'Native OPEN provenance is structurally invalid.') from exc
