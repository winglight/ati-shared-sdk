"""Frozen model entry terms and independent, certified Risk price calculation."""
from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_value as D, decimal_string, digest, utc_datetime
from .contract import content_hash
from .errors import require
from .model_market import OptionModelInputEvidence
from .model_pricing import UnderlyingThreshold, TargetProfitCap, calculate_research_proposals, PRICING_VERSION
from .models import ExecutionTarget, TemplatePin
from .semantics import structure_family
from .valuation import MODEL_VERSION
from .stress_pricing import StressScenarioCap

MODEL_ENTRY_VERSION="option-entry-model-1.0.0"


class OptionModelEntryPolicy(EvidenceModel):
    spec_hash: Hash
    template_pin: TemplatePin
    kind: Literal['T03', 'T05', 'T06']
    model_version: Literal['american_escrowed_crr.v1'] = MODEL_VERSION
    pricing_version: Literal['model-pricing/1'] = PRICING_VERSION
    target_at: str
    adverse_buffer: str
    threshold: UnderlyingThreshold | None = None
    profit_cap: TargetProfitCap | None = None
    stress_cap: StressScenarioCap | None = None

    @model_serializer(mode='wrap')
    def wire(self,handler):
        result=handler(self)
        if self.stress_cap is None:result.pop('stress_cap',None)
        return result

    @model_validator(mode='after')
    def fixed_terms(self):
        require(self.template_pin.kind=='PRICING' and D(self.adverse_buffer)>=0,
            'MODEL_POLICY_INVALID','Model entry needs a pricing pin and nonnegative adverse buffer.')
        require((self.kind=='T03' and self.threshold is not None and self.profit_cap is None) or
            (self.kind=='T05' and self.profit_cap is not None and self.threshold is None) or
            (self.kind=='T06' and self.stress_cap is not None and self.threshold is None and self.profit_cap is None),
            'MODEL_POLICY_INVALID','Freeze exactly the selected model template terms.')
        require(self.stress_cap is None or self.kind=='T06','MODEL_POLICY_INVALID','Stress terms belong only to T06.')
        target=utc_datetime(self.target_at)
        require(self.threshold is None or utc_datetime(self.threshold.valid_until)<=target,
            'UNDERLYING_TRIGGER_INVALID','Trigger validity cannot extend beyond the fixed target.')
        return self

    def check_spec(self, spec):
        definition = 'OptionPlanSpec' if spec.protocol == 'option-plan/1.0' else 'OptionExecutionSpec'
        require(spec.algorithm_versions.entry==MODEL_ENTRY_VERSION and
            self.spec_hash==content_hash(definition,spec.model_dump(mode='json')) and
            self.template_pin in spec.template_pins and D(spec.order_policy.max_adverse_slippage)==0,
            'MODEL_POLICY_CHANGED','Model terms must bind the exact plan and cannot add a second adverse buffer.')


class OptionModelExecutionCertificate(EvidenceModel):
    """Server-installed approval, separate from a user plan or a signed template."""
    certificate_id: Identifier
    revision: int = Field(ge=1)
    context: ExecutionTarget
    certification: Literal['PAPER_CERTIFIED','LIVE_CERTIFIED']
    kind: Literal['T03','T05','T06']
    model_version: Literal['american_escrowed_crr.v1'] = MODEL_VERSION
    pricing_version: Literal['model-pricing/1'] = PRICING_VERSION
    implementation_sha256: Hash
    vendor_report_sha256: Hash
    source_license_ref: Identifier
    reference_file_sha256: Hash
    underlying_feed: Identifier
    quote_time_basis: Literal['PROVIDER_QUOTE','PROVIDER_SNAPSHOT']
    structure: Identifier
    contract_ids: list[Identifier] = Field(min_length=1,max_length=4)
    max_groups: int = Field(ge=1)
    as_of: str
    expires_at: str

    @model_validator(mode='after')
    def validity(self):
        require(len(set(self.contract_ids))==len(self.contract_ids) and
            utc_datetime(self.as_of)<utc_datetime(self.expires_at),
            'MODEL_CERTIFICATE_INVALID','Model certification needs exact unique contracts and bounded validity.')
        return self

class OptionModelEntryEvidence(EvidenceModel):
    inputs: OptionModelInputEvidence
    certificate: OptionModelExecutionCertificate | None = None
    implementation_sha256: Hash | None = None
    policy_hash: Hash
    calculation: dict

    @model_serializer(mode='wrap')
    def source_wire(self, handler):
        wire = handler(self)
        if self.certificate is None: wire.pop('certificate', None)
        if self.implementation_sha256 is None: wire.pop('implementation_sha256', None)
        return wire

    def price(self, request, market, fee_policy, *, now: datetime):
        terms,spec=request.model_policy,request.spec
        require(terms is not None and self.policy_hash==digest(terms.model_dump(mode='json')),
            'MODEL_POLICY_CHANGED','Model evidence belongs to another frozen policy.')
        terms.check_spec(spec)
        q=self.inputs.query
        require(self.inputs.market==market and q.context==request.context and q.legs==spec.legs and q.bindings==spec.bindings and
            q.purpose=='ENTRY' and q.groups==spec.groups and q.risk_budget_cash==spec.risk_policy.max_loss_cash and
            q.max_age_ms==spec.entry_policy.max_quote_age_ms and q.max_leg_skew_ms==spec.entry_policy.max_leg_skew_ms and
            q.threshold==terms.threshold and q.profit_cap==terms.profit_cap and q.stress_cap==terms.stress_cap,
            'MODEL_INPUT_CHANGED','Risk model inputs must belong to the same executable quote, plan and fixed terms.')
        require(now < utc_datetime(terms.target_at), 'TARGET_EXPIRED', 'The frozen model target has expired.')
        require(now < utc_datetime(self.inputs.expires_at), 'MODEL_INPUT_STALE',
            'Refresh the expired model quotes within the confirmed monitoring window.')
        require(market.execution_shape is not None and market.execution_shape.get('net_tick') is not None,
            'PRICE_TICK_UNKNOWN','Model entry requires the current supported native net tick.')
        require(fee_policy.opening_fee_cash is not None and fee_policy.closing_fee_cash is not None,
            'FEE_ESTIMATE_UNAVAILABLE','Model entry requires both independent fee bounds.')
        fees=round_trip_fee_bound(request,fee_policy)
        require(terms.profit_cap is None or D(terms.profit_cap.round_trip_fee_bound_cash)>=D(fees),
            'TARGET_FEE_BOUND_TOO_SMALL','Frozen target-profit costs must cover current round-trip fees.')
        spreads={quote.contract_id:decimal_string(D(quote.ask)-D(quote.bid)) for quote in market.quotes
            if quote.ask is not None and quote.bid is not None}
        calculated=calculate_research_proposals(spec.legs,self.inputs.model_inputs,valuation_at=self.inputs.observed_at,
            target_at=terms.target_at,groups=spec.groups,net_tick=market.execution_shape['net_tick'],
            maximum_signed_debit=spec.order_policy.entry_signed_limit,adverse_buffer=terms.adverse_buffer,
            spreads=spreads,max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,total_fee_bound_cash=fees)
        variant=next(item for item in calculated['variants'] if item['variant_id']==terms.kind)
        require(variant['calculation_available'],next((code for code in variant['reason_codes']
            if code!='MODEL_INPUT_MISSING'),'MODEL_NOT_CONVERGED'),'Current model entry calculation is unavailable.')
        require(variant['calculation']==self.calculation,'MODEL_CALCULATION_CHANGED','Model price changed from its retained inputs.')
        require(request.assessment_phase=='PLAN_REVIEW' or terms.kind!='T03' or (variant['trigger_met'] is True and
            utc_datetime(terms.threshold.valid_from)<=now<utc_datetime(terms.threshold.valid_until)),
            'ENTRY_UNDERLYING_TRIGGER_NOT_MET','Current underlying quote has not reached the fixed trigger.')
        return D(variant['entry_signed_limit'])


def round_trip_fee_bound(request, policy):
    opening,closing=D(policy.opening_fee_cash),D(policy.closing_fee_cash)
    terms=request.replacement
    total=opening+closing if terms is None else max(opening*terms.opening_attempts+closing,
        D(terms.prior_fee_bound_cash)+opening)
    return decimal_string(total)
