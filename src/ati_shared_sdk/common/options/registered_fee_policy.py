"""Explicit operator-registered fee reserves, never broker what-if observations.

A definition is usable only when the Risk owner resolves its exact immutable
hash from its configured registry. The document hash records provenance; it is
not a signature, a broker guarantee, or caller authority to install a policy.
"""
from datetime import timedelta
from decimal import localcontext
from typing import Literal
from pydantic import Field, field_validator, model_validator
from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options import OptionExecutionRequest, OrderPreview
from .account_evidence import EvidenceModel, Hash, Identifier
from .models import ExecutionTarget, OptionExecutionSpec
from .canonical import decimal_string, decimal_value as D, digest, utc_datetime, utc_string
from .contract import content_hash
from .errors import OptionDomainError, require
from .market_calendar import OptionMarketCalendarEvidence
from .market_reads import market_scope
from .paper_entry_model import (_native, _payload, validate_paper_model_scope,
    validate_paper_model_calendar, PAPER_MODEL_TTL_SECONDS)
from .semantics import structure_family
from ..broker.options_validation import scope_of, validate_read_response


class RegisteredOptionFeePolicy(EvidenceModel):
    """Separately reviewed all-component PAPER reserves for each side/attempt."""
    schema_version: Literal['registered-option-fees.v1'] = 'registered-option-fees.v1'
    context: ExecutionTarget
    policy_id: Identifier
    revision: int = Field(ge=1)
    source_document_hash: Hash
    source_reference: Identifier
    coverage: Literal['ALL_COMMISSION_EXCHANGE_CLEARING_REGULATORY_FEES_PER_ATTEMPT']
    currency: Literal['USD'] = 'USD'
    structures: list[Literal['LONG_CALL', 'LONG_PUT', 'LONG_STRADDLE', 'LONG_STRANGLE']]
    underlying: str
    expiry_from: str
    expiry_through: str
    strike_min: str
    strike_max: str
    max_abs_order_price: str
    max_groups: int = Field(ge=1)
    max_attempts: int = Field(ge=1, le=100)
    opening_fixed_cash: str
    opening_per_contract_cash: str
    closing_fixed_cash: str
    closing_per_contract_cash: str
    as_of: str
    expires_at: str

    @field_validator('strike_min', 'strike_max', 'max_abs_order_price', 'opening_fixed_cash', 'opening_per_contract_cash', 'closing_fixed_cash', 'closing_per_contract_cash')
    @classmethod
    def cash(cls, value):
        require(D(value) >= 0, 'FEE_POLICY_INVALID', 'Registered fee reserves cannot be negative.')
        return decimal_string(D(value))

    @model_validator(mode='after')
    def checked(self):
        from datetime import date
        require(self.context.broker == 'IBKR' and self.context.environment == 'PAPER'
                and bool(self.structures) and len(self.structures) == len(set(self.structures))
                and self.underlying.isascii() and self.underlying.isalnum()
                and date.fromisoformat(self.expiry_from).isoformat() == self.expiry_from
                and date.fromisoformat(self.expiry_through).isoformat() == self.expiry_through
                and self.expiry_from <= self.expiry_through
                and 0 < D(self.strike_min) <= D(self.strike_max) and D(self.max_abs_order_price) > 0
                and utc_datetime(self.as_of) < utc_datetime(self.expires_at),
                'FEE_POLICY_INVALID', 'A fee reserve requires explicit bounded IBKR PAPER coverage.')
        return self

    def fees_for(self, spec, *, now):
        with localcontext() as ctx:
            ctx.prec = 160
            ceiling = D(spec.order_policy.entry_signed_limit) + D(spec.order_policy.max_adverse_slippage)
        require(spec.execution_target == self.context
                and utc_datetime(self.as_of) <= now < utc_datetime(self.expires_at)
                and structure_family([x.model_dump(mode='json') for x in spec.legs]) in self.structures
                and ceiling <= D(self.max_abs_order_price)
                and D(spec.exit_policy.initial_stop_value) <= D(self.max_abs_order_price)
                and spec.groups <= self.max_groups and spec.order_policy.max_attempts <= self.max_attempts
                and all(x.contract.underlying == self.underlying and x.contract.currency == self.currency
                        and self.expiry_from <= x.contract.expiry <= self.expiry_through
                        and D(self.strike_min) <= D(x.contract.strike) <= D(self.strike_max) for x in spec.legs),
                'FEE_POLICY_SCOPE_UNAVAILABLE', 'The independent fee source does not cover this exact plan and time.')
        with localcontext() as ctx:
            ctx.prec = 160
            contracts = spec.groups * sum(abs(x.ratio) for x in spec.legs)
            return tuple(D(getattr(self, side+'_fixed_cash')) + contracts * D(getattr(self, side+'_per_contract_cash'))
                         for side in ('opening','closing'))


class NativeOpenRegisteredFeeEvidence(EvidenceModel):
    schema_version: Literal['native-open-registered-fees.v1'] = 'native-open-registered-fees.v1'
    coverage: Literal['PAPER_RESERVE_POLICY_NOT_BROKER_FEE_GUARANTEE'] = 'PAPER_RESERVE_POLICY_NOT_BROKER_FEE_GUARANTEE'
    spec: OptionExecutionSpec
    calendar: OptionMarketCalendarEvidence
    opening_request: dict
    opening_preview: dict
    fee_policy: RegisteredOptionFeePolicy

    def replay(self):
        opening = _native(self.opening_request, OptionExecutionRequest)
        preview = _native(self.opening_preview, OrderPreview)
        as_of = utc_datetime(preview.observed_at)
        spec = validate_paper_model_scope(self.spec, now=as_of)
        validate_paper_model_calendar(spec, self.calendar, now=as_of)
        plan_hash = content_hash('OptionExecutionSpec', spec.model_dump(mode='json'))
        with localcontext() as ctx:
            ctx.prec = 160
            ceiling = D(spec.order_policy.entry_signed_limit) + D(spec.order_policy.max_adverse_slippage)
        require(scope_of(opening) == market_scope(spec.execution_target)
                and opening.plan_hash == plan_hash and opening.groups == spec.groups
                and opening.order_type == 'LMT' and opening.tif == 'DAY' and opening.max_slippage == '0'
                and D(opening.signed_limit) == ceiling
                and opening.authorization_ref == 'BROKER_PREVIEW_NO_EXECUTION_AUTHORITY'
                and len(opening.legs) == len(spec.legs),
                'REGISTERED_FEE_OPEN_MISMATCH', 'A genuine exact OPEN what-if remains mandatory.')
        bindings = {b.leg_id:b for b in spec.bindings}
        for native, leg in zip(opening.legs, spec.legs):
            binding = bindings[leg.leg_id]
            require(native.leg_id == leg.leg_id and native.side == 'BUY' and native.position_effect == 'OPEN'
                    and native.ratio == leg.ratio == 1 and native.binding.adapter_id == 'ibkr_paper'
                    and native.binding.canonical_id == leg.contract.contract_id
                    and native.binding.broker_contract_id == binding.provider_contract_id
                    and native.binding.local_symbol == binding.local_symbol
                    and native.binding.exchange == binding.exchange == 'SMART'
                    and utc_datetime(native.binding.qualified_at) <= as_of,
                    'REGISTERED_FEE_OPEN_MISMATCH', 'The OPEN observation must preserve the qualified leg vector.')
        validate_read_response(opening, preview, adapter_id='ibkr_paper')
        require(preview.source == 'BROKER_WHAT_IF' and preview.currency == 'USD'
                and as_of < utc_datetime(opening.valid_until),
                'REGISTERED_FEE_OPEN_MISMATCH', 'The current native OPEN observation is required independently of fees.')
        require(preview.native_costs is not None
                and preview.native_costs.observed_at == preview.observed_at, 'REGISTERED_FEE_OPEN_MISMATCH',
                'The original OPEN request binding must remain in its native observation, even when native fees are unknown.')
        try:
            preview.native_costs.require_request(opening)
        except BrokerContractError as exc:
            raise OptionDomainError('REGISTERED_FEE_OPEN_MISMATCH', 'Native OPEN evidence belongs to another request.') from exc
        opening_fee, closing_fee = self.fee_policy.fees_for(spec, now=as_of)
        expires = min(as_of + timedelta(seconds=PAPER_MODEL_TTL_SECONDS), utc_datetime(opening.valid_until),
            utc_datetime(self.calendar.expires_at), utc_datetime(self.calendar.entry_deadline),
            utc_datetime(self.fee_policy.expires_at))
        require(as_of < expires, 'EXPOSURE_ESTIMATE_EXPIRED', 'Native observation and fee policy validity must overlap.')
        with localcontext() as ctx:
            ctx.prec = 160
            closing_reserve = closing_fee * spec.order_policy.max_attempts
            funded = ceiling * spec.groups * 100 + opening_fee * spec.order_policy.max_attempts + closing_reserve
            bp = max(funded, D(preview.required_buying_power_cash)) if preview.required_buying_power_cash is not None else funded
        return dict(context=spec.execution_target, plan_hash=plan_hash,
            policy_id='ibkr-paper-registered-fee-reserve', revision=1,
            source_ref='registered-fee-'+digest(self.model_dump(mode='json')),
            method='NATIVE_OPEN_REGISTERED_FEES', certification=None,
            required_cash_bound=decimal_string(funded), required_buying_power_bound=decimal_string(bp),
            incremental_risk_cash_bound=decimal_string(funded), assignment_cash_requirement='0',
            opening_fee_cash=decimal_string(opening_fee), closing_fee_cash=decimal_string(closing_reserve),
            as_of=utc_string(as_of), expires_at=utc_string(expires))

    @model_validator(mode='after')
    def checked(self):
        self.replay()
        return self
