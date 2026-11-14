"""Conditional plan preparation is never an entry evaluation or permit."""
from typing import Literal
from decimal import localcontext
from pydantic import model_validator, model_serializer
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
from .account_evidence import EvidenceModel, Hash
from .account_client import AccountEvidenceSnapshot
from .canonical import decimal_value as D, decimal_string, digest, utc_datetime
from .contract import content_hash
from .economics import expiry_risk
from .entry_risk import OptionEntryRequest, OptionEntryPolicyEvidence, _native_financial_metrics
from .native_open_evidence import NATIVE_OPEN_METHOD
from .errors import require
from .market_calendar import OptionMarketCalendarEvidence
from .market_reads import market_scope
from .premium_income import cash_secured_put_collateral
from .schedule import entry_day, entry_window
from .semantics import structure_family, execution_status_available


class PlanPreparationMetrics(EvidenceModel):
    max_loss_cash: str
    total_fee_bound_cash: str | None
    required_cash: str
    required_buying_power: str
    incremental_max_loss_cash: str
    assignment_cash_requirement: str
    gross_max_loss_cash: str | None = None
    broker_reported_opening_fee_cash: str | None = None
    fee_coverage: Literal['BROKER_OPEN_ESTIMATE_FUTURE_FEES_UNKNOWN'] | None = None

    @model_serializer(mode='wrap')
    def preserve_legacy_metrics(self, handler):
        wire = handler(self)
        if self.fee_coverage is None:
            for name in ('gross_max_loss_cash', 'broker_reported_opening_fee_cash', 'fee_coverage'):
                wire.pop(name, None)
        return wire


def assess_preparation(request, account, calendar, policy, capabilities, *, now):
    """Check fixed economics and independent capacity; leave live inputs unknown."""
    require(policy.method not in {'NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE'},
        'LOCAL_FEE_MODEL_BACKTEST_ONLY', 'Local fee schedules cannot supply current trading-research fees.')
    with localcontext() as context:
        context.prec=160
        return _assess_preparation(request,account,calendar,policy,capabilities,now=now)


def _assess_preparation(request, account, calendar, policy, capabilities, *, now):
    spec, target = request.spec, request.context
    require(request.assessment_phase=='PLAN_REVIEW' and request.replacement is None,
        'PLAN_PREPARATION_SCOPE_INVALID','Only a fixed new plan can be prepared.')
    require(request.model_policy is None,'MODEL_PREPARATION_UNAVAILABLE',
        'Model plans still require their independently evaluated model terms.')
    account.require_fresh(now)
    require(account.complete and account.observation.execution_target==target,
        'ACCOUNT_RECONCILIATION_REQUIRED','Preparation needs the exact reconciled account.')
    require(all(0<=(now-utc_datetime(at)).total_seconds()*1000<=spec.risk_policy.account_snapshot_max_age_ms
        for at in (account.observation.as_of,account.ownership.as_of,*(position.broker_as_of for position in account.observation.positions))),
        'ACCOUNT_SNAPSHOT_STALE','Preparation must respect the fixed account freshness bound.')
    require(policy.context==target and policy.plan_hash==content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))
        and utc_datetime(policy.as_of)<=now<utc_datetime(policy.expires_at),
        'EXPOSURE_POLICY_UNAVAILABLE','Current exact-plan funding and fee bounds are required.')
    require(policy.method == NATIVE_OPEN_METHOD or policy.opening_fee_cash is not None and policy.closing_fee_cash is not None,
        'FEE_ESTIMATE_UNAVAILABLE','Unknown fees cannot be treated as zero.')
    require(policy.method not in {'BROKER_WHAT_IF', NATIVE_OPEN_METHOD} or (now-utc_datetime(policy.as_of)).total_seconds()<=5,
        'EXPOSURE_ESTIMATE_EXPIRED','Native what-if evidence must remain current.')
    day=calendar.query.trade_date
    require(calendar.query.context==target and calendar.query.legs==spec.legs and calendar.query.bindings==spec.bindings
        and not calendar.reason_codes and calendar.entry_deadline is not None and calendar.due_at is not None
        and now<utc_datetime(calendar.expires_at) and day==entry_day(spec,now,review=True),
        'CALENDAR_UNAVAILABLE','Preparation needs the exact native trading calendar.')
    start,end=entry_window(spec,day)
    require(start<end and now<min(end,utc_datetime(calendar.entry_deadline))
        and (spec.entry_policy.schedule is not None or utc_datetime(spec.exit_policy.due_at)<=utc_datetime(calendar.due_at))
        and all(leg.contract.expiry>=day for leg in spec.legs),
        'ENTRY_WINDOW_CLOSED','The fixed plan must still have a future valid entry window.')
    native=option_from_payload(OptionCapabilities,capabilities)
    require(native.scope==market_scope(target),'EXECUTION_TARGET_CHANGED','Native route belongs to another account or generation.')
    family=structure_family([leg.model_dump(mode='json') for leg in spec.legs])
    require(utc_datetime(native.observed_at)<=now<utc_datetime(native.expires_at),
        'CAPABILITY_EXPIRED','Native route metadata must be current.')
    shapes=[s for s in native.shapes if s.structure==family and s.route=='NATIVE'
        and execution_status_available(s.capability.status,target) and s.net_tick is not None
        and len(spec.legs)<=s.max_legs and all(abs(leg.ratio)<=s.max_ratio for leg in spec.legs)
        and (len(spec.legs)==1 or s.native_combo)]
    price=D(spec.order_policy.entry_signed_limit)
    require(any(price%D(s.net_tick)==0 and (price!=0 or s.zero_net_price) for s in shapes),
        'NATIVE_OPERATION_UNAVAILABLE','An exact supported native route and limit tick are required.')
    # Slippage and all permitted opening attempts must fit the frozen loss cap.
    ceiling=price+D(spec.order_policy.max_adverse_slippage)
    if policy.method == NATIVE_OPEN_METHOD:
        result = _native_financial_metrics(spec, policy, ceiling, account)
        result.pop('entry_cashflow')
        return PlanPreparationMetrics(**result)
    fees=D(policy.opening_fee_cash)*spec.order_policy.max_attempts+D(policy.closing_fee_cash)
    payoff=expiry_risk(spec.legs,entry_signed_price=decimal_string(ceiling),groups=spec.groups,total_fee_bound_cash=decimal_string(fees))
    require(not payoff.unbounded and payoff.max_loss_cash is not None,'UNBOUNDED_RISK','Prepared economics must have bounded expiry loss.')
    collateral=cash_secured_put_collateral(spec.legs,spec.groups)
    assignment=max(D(policy.assignment_cash_requirement),collateral)
    cash=max(D(policy.required_cash_bound),max(D('0'),ceiling*spec.groups*spec.legs[0].contract.multiplier)+assignment+fees)
    bp=max(D(policy.required_buying_power_bound),payoff.max_loss_cash,collateral)
    incremental=max(D(policy.incremental_risk_cash_bound),payoff.max_loss_cash)
    require(incremental<=D(spec.risk_policy.max_loss_cash) and bp<=D(spec.risk_policy.max_bp_claim),
        'PLAN_RISK_LIMIT_EXCEEDED','Prepared loss or funding exceeds its explicit bounds.')
    require(assignment<=D(spec.risk_policy.assignment_cash_bound),'ASSIGNMENT_CASH_EXCEEDED','Interim delivery funding exceeds the plan bound.')
    require(account.observation.option_buying_power is not None and bp<=D(account.observation.option_buying_power)
        and cash<=D(account.observation.cash_available),'ACCOUNT_BP_EXCEEDED','Current funds cannot cover this plan.')
    return PlanPreparationMetrics(max_loss_cash=decimal_string(payoff.max_loss_cash),total_fee_bound_cash=decimal_string(fees),
        required_cash=decimal_string(cash),required_buying_power=decimal_string(bp),incremental_max_loss_cash=decimal_string(incremental),
        assignment_cash_requirement=decimal_string(assignment))


class PlanPreparationEvidence(EvidenceModel):
    request: OptionEntryRequest
    account: AccountEvidenceSnapshot
    calendar: OptionMarketCalendarEvidence
    policy: OptionEntryPolicyEvidence
    capabilities: dict
    metrics: PlanPreparationMetrics
    evaluated_at: str
    evidence_hash: Hash
    execution_authority: Literal[False] = False
    pending_checks: list[Literal['EXECUTABLE_QUOTES','CURRENT_GREEKS','ENTRY_TRIGGERS','CURRENT_FUNDING','GUARDIAN_AND_WRITER','MODEL_CERTIFICATION']]

    @model_validator(mode='after')
    def check(self):
        require(self.pending_checks==['EXECUTABLE_QUOTES','CURRENT_GREEKS','ENTRY_TRIGGERS','CURRENT_FUNDING','GUARDIAN_AND_WRITER'],
            'PLAN_PREPARATION_INVALID','Live entry checks must remain explicitly pending.')
        # Immutable legacy evidence may be replayed for reading, but the public
        # assessment above does not issue new local-fee trading preparations.
        with localcontext() as context:
            context.prec = 160
            expected=_assess_preparation(self.request,self.account,self.calendar,self.policy,self.capabilities,now=utc_datetime(self.evaluated_at))
        require(expected==self.metrics and self.evidence_hash==digest(self.model_dump(mode='json',exclude={'evidence_hash'})),
            'PLAN_PREPARATION_INVALID','Preparation evidence or fixed economics changed.')
        return self


class PlanPreparationDecision(EvidenceModel):
    request_hash: Hash
    prepared: bool
    reasons: list[str]
    evidence: PlanPreparationEvidence | None
    execution_authority: Literal[False] = False
    basis: Literal['CONDITIONAL_PLAN_PREPARATION'] = 'CONDITIONAL_PLAN_PREPARATION'

    @model_validator(mode='after')
    def check(self):
        require(self.prepared==(self.evidence is not None) and (not self.prepared or not self.reasons),
            'PLAN_PREPARATION_INVALID','Preparation outcome contradicts its retained evidence.')
        if self.evidence:
            require(self.request_hash==digest(self.evidence.request.model_dump(mode='json')),
                'PLAN_PREPARATION_INVALID','Preparation refers to another request.')
        return self
