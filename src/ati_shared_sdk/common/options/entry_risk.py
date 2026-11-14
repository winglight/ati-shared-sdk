"""Deterministic option entry assessment from independently sourced evidence."""

from decimal import localcontext
from datetime import timedelta
from typing import Literal

from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability
from pydantic import Field, field_validator, model_validator, model_serializer, ValidationInfo

from .account_client import AccountEvidenceSnapshot
from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .contract import content_hash
from .economics import expiry_risk, portfolio_greeks, quote_value
from .errors import require
from .market import OptionMarketEvidence
from .schedule import entry_day, entry_window
from .underlying_market import UnderlyingSnapshot, UnderlyingHistoryPage, protective_underlying_price
from .market_calendar import OptionMarketCalendarEvidence
from .models import ExecutionTarget, OptionExecutionSpec
from .reprice import OptionEntryReplacementTerms
from .model_entry import OptionModelEntryPolicy, OptionModelEntryEvidence, MODEL_ENTRY_VERSION
from .semantics import SUPPORTED_STRUCTURES, structure_family, execution_status_available
from .premium_income import cash_secured_put_collateral
from .paper_entry_model import PaperEntryModelEvidence
from .registered_fee_policy import NativeOpenRegisteredFeeEvidence
from .profile_fee_evidence import NativeOpenProfileFeeEvidence
from .native_open_evidence import NativeOpenBrokerEvidence, NATIVE_OPEN_METHOD


class OptionEntryPolicyEvidence(EvidenceModel):
    """Server-provisioned bounds for one exact plan and account.

    This is not a user risk limit or a browser-supplied estimate. Certified
    sources cover interim assignment/funding and fees, not just expiry payoff.
    PAPER_MODEL_ESTIMATE instead retains its explicitly limited source/model
    assumptions and cannot claim a broker certificate or future-fee guarantee.
    NATIVE_OPEN_BROKER_OBSERVED covers gross price funding and a directly
    reported OPEN estimate only; unknown future fees are not an all-in bound.
    """
    context: ExecutionTarget
    plan_hash: Hash
    policy_id: Identifier
    revision: int = Field(ge=1)
    source_ref: Identifier
    method: Literal["BROKER_WHAT_IF", "CERTIFIED_CONSERVATIVE", "PAPER_MODEL_ESTIMATE", "NATIVE_OPEN_REGISTERED_FEES", "NATIVE_OPEN_PROFILE_FEE_ESTIMATE", "NATIVE_OPEN_BROKER_OBSERVED"]
    certification: Literal["PAPER_CERTIFIED", "LIVE_CERTIFIED"] | None = None
    required_cash_bound: str
    required_buying_power_bound: str
    incremental_risk_cash_bound: str
    assignment_cash_requirement: str
    opening_fee_cash: str | None
    closing_fee_cash: str | None
    as_of: str
    expires_at: str
    paper_model: PaperEntryModelEvidence | None = None
    registered_fee_model: NativeOpenRegisteredFeeEvidence | None = None
    profile_fee_model: NativeOpenProfileFeeEvidence | None = None
    native_open_model: NativeOpenBrokerEvidence | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_policy(self, handler):
        wire = handler(self)
        if self.paper_model is None:
            wire.pop("paper_model", None)
        if self.registered_fee_model is None:
            wire.pop("registered_fee_model", None)
        if self.profile_fee_model is None:
            wire.pop("profile_fee_model", None)
        if self.native_open_model is None:
            wire.pop("native_open_model", None)
        return wire

    @field_validator("required_cash_bound", "required_buying_power_bound", "incremental_risk_cash_bound",
                     "assignment_cash_requirement", "opening_fee_cash", "closing_fee_cash")
    @classmethod
    def cash(cls, value):
        if value is None:
            return None
        require(decimal_value(value) >= 0, "EXPOSURE_ESTIMATE_INVALID", "Funding and fee amounts cannot be negative.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def dates(self):
        require(utc_datetime(self.as_of) < utc_datetime(self.expires_at), "EXPOSURE_ESTIMATE_EXPIRED", "Policy evidence needs bounded validity.")
        require((self.method == "PAPER_MODEL_ESTIMATE") == (self.paper_model is not None),
                "PAPER_MODEL_EVIDENCE_INVALID", "Only the explicit PAPER model method may carry model evidence.")
        if self.paper_model is not None:
            expected = self.paper_model.replay()
            require(all(getattr(self, name) == value for name, value in expected.items()),
                    "PAPER_MODEL_EVIDENCE_INVALID", "PAPER model policy differs from its retained source replay.")
        require((self.method == "NATIVE_OPEN_REGISTERED_FEES") == (self.registered_fee_model is not None),
                "REGISTERED_FEE_EVIDENCE_INVALID", "Independent fees require their original mixed-source proof.")
        if self.registered_fee_model is not None:
            expected = self.registered_fee_model.replay()
            require(all(getattr(self, name) == value for name, value in expected.items()),
                    "REGISTERED_FEE_EVIDENCE_INVALID", "Mixed source policy differs from its retained proof.")
        require((self.method == 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE') == (self.profile_fee_model is not None),
                'PROFILE_FEE_EVIDENCE_INVALID', 'Profile fee funding requires its original typed independent sources.')
        if self.profile_fee_model is not None:
            expected = self.profile_fee_model.replay()
            require(all(getattr(self, name) == value for name, value in expected.items()),
                    'PROFILE_FEE_EVIDENCE_INVALID', 'Profile fee policy differs from its retained source replay.')
        require((self.method == NATIVE_OPEN_METHOD) == (self.native_open_model is not None),
                'NATIVE_OPEN_EVIDENCE_INVALID', 'Native funding requires its original exact OPEN observation.')
        if self.native_open_model is not None:
            expected = self.native_open_model.replay()
            require(all(getattr(self, name) == value for name, value in expected.items()),
                    'NATIVE_OPEN_EVIDENCE_INVALID', 'Native funding differs from its retained source replay.')
        return self


class OptionEntryRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    round_id: Identifier
    order_group_id: Identifier
    intent_id: Identifier
    spec: OptionExecutionSpec
    replacement: OptionEntryReplacementTerms | None = None
    model_policy: OptionModelEntryPolicy | None = None
    assessment_phase: Literal["ENTRY","PLAN_REVIEW"] = "ENTRY"
    entry_expires_at: str | None = None

    @model_serializer(mode="wrap")
    def preserve_initial_entry(self, handler):
        wire = handler(self)
        if self.entry_expires_at is None: wire.pop("entry_expires_at", None)
        if self.replacement is None:
            wire.pop("replacement", None)
        if self.model_policy is None:
            wire.pop("model_policy", None)
        if self.assessment_phase=="ENTRY":
            wire.pop("assessment_phase",None)
        return wire

    @model_validator(mode="after")
    def scope(self):
        require(self.context == self.spec.execution_target, "EXECUTION_TARGET_CHANGED", "Entry request differs from the confirmed plan.")
        require((self.spec.algorithm_versions.entry==MODEL_ENTRY_VERSION)==(self.model_policy is not None),
            "MODEL_POLICY_REQUIRED","The model entry algorithm requires its exact frozen companion policy.")
        if self.entry_expires_at:
            expiry = utc_datetime(self.entry_expires_at)
            start, end = entry_window(self.spec, entry_day(self.spec, expiry - timedelta(microseconds=1)))
            require(start < expiry <= end, 'ENTRY_WINDOW_CLOSED', 'Monitoring expiry may only shorten the confirmed window.')
        # Any limit-price plan can be confirmed before its entry price is hit.
        # Actual preparation remains restricted to the ENTRY phase.
        if self.model_policy is not None:
            self.model_policy.check_spec(self.spec)
        return self


class OptionEntryMetrics(EvidenceModel):
    signed_entry_price: str
    entry_cashflow: str
    total_fee_bound_cash: str | None
    max_loss_cash: str
    required_cash: str
    required_buying_power: str
    incremental_max_loss_cash: str
    assignment_cash_requirement: str
    delta_shares: str
    gamma_shares_per_dollar: str
    vega_cash_per_vol_point: str
    theta_cash_per_day: str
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


def entry_evidence_expiry(request, account, market, calendar, policy, model=None, underlying=None, closed_bars=None):
    spec = request.spec
    quote_age = timedelta(milliseconds=spec.entry_policy.max_quote_age_ms)
    account_age = timedelta(milliseconds=min(5000, spec.risk_policy.account_snapshot_max_age_ms))
    limits = [utc_datetime(market.expires_at), utc_datetime(calendar.expires_at), utc_datetime(policy.expires_at),
        entry_window(spec, calendar.query.trade_date)[1], utc_datetime(calendar.entry_deadline),
        utc_datetime(account.capabilities.valid_until),
        *(utc_datetime(value) + account_age for value in (account.observation.as_of, account.ownership.as_of,
            *(position.broker_as_of for position in account.observation.positions))),
        *(utc_datetime(value) + quote_age for quote in market.quotes for value in (quote.as_of, quote.greeks_as_of) if value is not None)]
    if spec.valuation_scenario and spec.valuation_scenario.opinion_enabled:
        limits.append(utc_datetime(spec.valuation_scenario.target_at))
    if underlying is not None:
        limits.append(utc_datetime(underlying.as_of) + quote_age)
    if request.spec.entry_policy.closed_bar_trigger is not None and request.assessment_phase=='ENTRY':
        from .closed_bar_trigger import closed_bar_deadline
        limits.append(closed_bar_deadline(request.spec,closed_bars,now=utc_datetime(market.observed_at))[1])
    if request.entry_expires_at:
        limits.append(utc_datetime(request.entry_expires_at))
    if policy.method in {"BROKER_WHAT_IF", "NATIVE_OPEN_REGISTERED_FEES", "NATIVE_OPEN_PROFILE_FEE_ESTIMATE", NATIVE_OPEN_METHOD}:
        limits.append(utc_datetime(policy.as_of) + timedelta(seconds=5))
    if model is not None:
        limits.extend([utc_datetime(model.inputs.expires_at),
            utc_datetime(request.model_policy.target_at)])
        if request.model_policy.threshold is not None:
            limits.append(utc_datetime(request.model_policy.threshold.valid_until))
    return min(limits)


def assess_entry(request, account, market, calendar, policy, *, now, model=None, underlying=None, closed_bars=None):
    require(account.observation.recovery_context is None and market.recovery_context is None,
        'RECOVERY_REDUCE_ONLY', 'A recovered historical scope is limited to existing-position reductions.')
    spec, target = request.spec, request.context
    require(policy.native_open_model is None or request.assessment_phase != 'ENTRY'
        or policy.native_open_model.purpose == 'ENTRY', 'NATIVE_OPEN_REVIEW_ONLY',
        'A read-only native OPEN review cannot authorize an entry.')
    require(policy.method not in {'NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE'},
        'LOCAL_FEE_MODEL_BACKTEST_ONLY', 'Local fee schedules are backtest-only; legacy evidence cannot authorize trading or trading research.')
    require(request.replacement is None or policy.method == NATIVE_OPEN_METHOD
        or request.replacement.prior_fee_bound_cash is not None, 'FEE_ESTIMATE_UNAVAILABLE',
        'Legacy all-in fee methods cannot consume an unknown prior fee bound.')
    require(policy.profile_fee_model is None or request.assessment_phase != 'ENTRY'
            or policy.profile_fee_model.purpose == 'ENTRY', 'PROFILE_FEE_REVIEW_ONLY',
            'A read-only profile fee review cannot authorize an entry.')
    if spec.valuation_scenario and spec.valuation_scenario.opinion_enabled:
        require(now < utc_datetime(spec.valuation_scenario.target_at), 'TARGET_EXPIRED', 'The fixed opinion target has expired; reconfirm a new plan.')
    plan_hash = content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
    require(policy.context == target and policy.plan_hash == plan_hash
            and utc_datetime(policy.as_of) <= now < utc_datetime(policy.expires_at),
            "EXPOSURE_POLICY_UNAVAILABLE", "No current funding/fee bounds cover this exact plan.")
    require(policy.method not in {"BROKER_WHAT_IF", "NATIVE_OPEN_REGISTERED_FEES", "NATIVE_OPEN_PROFILE_FEE_ESTIMATE", NATIVE_OPEN_METHOD} or now - utc_datetime(policy.as_of) <= timedelta(seconds=5),
            "EXPOSURE_ESTIMATE_EXPIRED", "Broker what-if results require a fresh funding estimate.")
    require(policy.method == NATIVE_OPEN_METHOD or policy.opening_fee_cash is not None and policy.closing_fee_cash is not None,
            "FEE_ESTIMATE_UNAVAILABLE", "Opening and emergency closing fee bounds are required.")
    if spec.exit_policy.profit_gate is not None and policy.method != NATIVE_OPEN_METHOD:
        require(decimal_value(spec.exit_policy.profit_gate.closing_fee_bound_cash_per_group)*spec.groups>=decimal_value(policy.closing_fee_cash),
            'PROFIT_GATE_FEE_BOUND_TOO_SMALL','Profit-gated protection must cover the current independent closing fee bound.')
    require(account.observation.execution_target == target and account.complete,
            "ACCOUNT_RECONCILIATION_REQUIRED", "Entry needs independent reconciled account evidence.")
    account.require_fresh(now)
    require(all(0 <= (now - utc_datetime(value)).total_seconds() * 1000 <= spec.risk_policy.account_snapshot_max_age_ms
                for value in (account.observation.as_of, account.ownership.as_of,
                    *(position.broker_as_of for position in account.observation.positions))),
            "ACCOUNT_SNAPSHOT_STALE", "Account evidence exceeds the confirmed age limit.")
    family = structure_family([leg.model_dump(mode="json") for leg in spec.legs])
    require(family in SUPPORTED_STRUCTURES,
            "STRUCTURE_NOT_RELEASED", "This option structure is not implemented.")
    require(calendar.query.context == target and calendar.query.legs == spec.legs and calendar.query.bindings == spec.bindings
            and (entry_day(spec, now, review=True) <= calendar.query.trade_date <= spec.entry_policy.schedule.valid_to if request.assessment_phase == "PLAN_REVIEW" and spec.entry_policy.schedule else calendar.query.trade_date == entry_day(spec, now)) and not calendar.reason_codes
            and now < utc_datetime(calendar.expires_at) and calendar.due_at is not None and calendar.entry_deadline is not None,
            "CALENDAR_UNAVAILABLE", "The exact trading day's current calendar is required.")
    start, end = entry_window(spec, calendar.query.trade_date)
    end = min(end, utc_datetime(calendar.entry_deadline))
    if request.entry_expires_at: end = min(end, utc_datetime(request.entry_expires_at))
    if spec.entry_policy.schedule is not None:
        end = min(end, *(utc_datetime(row['session_close_at']) - timedelta(minutes=spec.entry_policy.schedule.day_stop_minutes)
            for row in calendar.calendar['sessions']))
    review = request.assessment_phase == 'PLAN_REVIEW' and spec.entry_policy.schedule is not None
    require(start < end and now < end and (review or start <= now)
            and (spec.entry_policy.schedule is not None or utc_datetime(spec.exit_policy.due_at) <= utc_datetime(calendar.due_at))
            and (review or all(utc_datetime(row['session_open_at']) <= now < utc_datetime(row['broker_entry_cutoff_at'])
                    for row in calendar.calendar['sessions'])),
            'ENTRY_WINDOW_CLOSED', 'The plan exceeds the current entry or closing deadline.')
    require(market.query.context == target and market.query.legs == spec.legs and market.query.bindings == spec.bindings
            and market.query.purpose == "ENTRY" and market.executable and execution_status_available(market.capability_status, target)
            and now < utc_datetime(market.expires_at), "ENTRY_QUOTE_INVALID", "A current executable ENTRY snapshot is required.")
    quoted = quote_value(spec.legs, market.quotes, now=now, purpose="ENTRY", max_age_ms=spec.entry_policy.max_quote_age_ms,
        max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms, allowed_sources=frozenset({(target.broker, market.feed)}), execution_target=target)
    require(quoted.value is not None and not quoted.reasons, "ENTRY_QUOTE_INVALID", "Entry prices are not executable.")
    if spec.entry_policy.underlying_trigger is not None:
        spot = decimal_value(protective_underlying_price(underlying, spec, market, now))
        trigger = spec.entry_policy.underlying_trigger
        crossed = spot <= decimal_value(trigger.level) if trigger.direction == 'AT_OR_BELOW' else spot >= decimal_value(trigger.level)
        require(request.assessment_phase == 'PLAN_REVIEW' or crossed, 'ENTRY_UNDERLYING_TRIGGER_NOT_MET', 'Underlying entry condition is not met.')
    if spec.plan_profile == 'T10' and request.assessment_phase == 'ENTRY':
        session_open = max(utc_datetime(row['session_open_at']) for row in calendar.calendar['sessions'])
        require(all(utc_datetime(quote.as_of) >= session_open for quote in market.quotes),
            'SESSION_QUOTE_REQUIRED', 'T10 requires new option quotes from the current native session, without changing the frozen limit.')
    if spec.entry_policy.closed_bar_trigger is not None and request.assessment_phase=='ENTRY':
        from .closed_bar_trigger import check_closed_breakout
        check_closed_breakout(spec,closed_bars,underlying,market,now=now)
    terms = request.replacement
    require((request.model_policy is None)==(model is None),"MODEL_INPUT_MISSING",
        "Model entries need independently sourced inputs and a calculation.")
    price = decimal_value(terms.signed_limit if terms else spec.order_policy.entry_signed_limit)
    risk_price = decimal_value(terms.conservative_price) if terms else price
    if model is not None:
        ceiling = model.price(request,market,policy,now=now)
        require(terms is None or price<=ceiling,"MODEL_PRICE_POLICY_EXCEEDED",
            "Replacement limit exceeds the independently recomputed model ceiling.")
        if terms is None:
            price = ceiling
            risk_price = decimal_value(spec.order_policy.entry_signed_limit)
    if terms is not None:
        with localcontext() as context:
            context.prec = 160
            require(terms.remaining_groups <= spec.groups and terms.opening_attempts <= spec.order_policy.max_attempts
                    and price <= decimal_value(spec.order_policy.entry_signed_limit) + decimal_value(spec.order_policy.max_adverse_slippage)
                    and (terms.prior_fee_bound_cash is None and policy.method == NATIVE_OPEN_METHOD
                        or terms.prior_fee_bound_cash is not None and decimal_value(terms.prior_fee_bound_cash) >= 0)
                    and risk_price >= max(price, decimal_value(spec.order_policy.entry_signed_limit)),
                    "PRICE_POLICY_EXCEEDED", "Replacement assessment must cover the whole confirmed round and original bounds.")
    # A fixed LMT order may rest below the current offer. IB enforces its
    # limit; the offer is a pricing reference rather than an entry permission.
    require(request.assessment_phase=="PLAN_REVIEW" or (request.model_policy is None and (spec.valuation_scenario is None or spec.plan_profile in {'T02','T08'})) or quoted.value <= price,
        "ENTRY_TRIGGER_NOT_MET", "The current entry price exceeds the model entry threshold.")
    require(market.execution_shape is not None, "NATIVE_OPERATION_UNAVAILABLE", "Entry needs supported native routing evidence.")
    shape = option_from_payload(OptionShapeCapability, market.execution_shape)
    require(shape.structure == family and shape.route == "NATIVE" and execution_status_available(shape.capability.status, target)
            and shape.net_tick is not None and len(spec.legs) <= shape.max_legs
            and all(abs(leg.ratio) <= shape.max_ratio for leg in spec.legs)
            and (len(spec.legs) == 1 or shape.native_combo), "NATIVE_OPERATION_UNAVAILABLE", "Native route cannot execute the confirmed plan.")
    with localcontext() as context:
        context.prec = 160
        require(price % decimal_value(shape.net_tick) == 0 and (price != 0 or shape.zero_net_price),
                "PRICE_OFF_TICK", "The confirmed signed limit is not executable on this native route.")
    greeks = portfolio_greeks(spec.legs, {leg.leg_id: spec.groups * leg.ratio for leg in spec.legs}, market.quotes,
        now=now, max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
    risk = spec.risk_policy
    require(abs(greeks.delta_shares) <= decimal_value(risk.max_abs_net_delta_shares)
            and abs(greeks.gamma_shares_per_dollar) <= decimal_value(risk.max_abs_gamma_shares_per_dollar)
            and abs(greeks.vega_cash_per_vol_point) <= decimal_value(risk.max_abs_vega_cash_per_vol_point),
            "GREEKS_LIMIT_EXCEEDED", "Actual contract quantities exceed confirmed Greek limits.")
    money = _financial_metrics(spec,policy,risk_price,terms,account)
    return OptionEntryMetrics(signed_entry_price=decimal_string(price), **money,
        delta_shares=decimal_string(greeks.delta_shares),
        gamma_shares_per_dollar=decimal_string(greeks.gamma_shares_per_dollar), vega_cash_per_vol_point=decimal_string(greeks.vega_cash_per_vol_point),
        theta_cash_per_day=decimal_string(greeks.theta_cash_per_day))


def _financial_metrics(spec,policy,risk_price,terms,account):
    """The same cash arithmetic for current admission and immutable archives."""
    if policy.method == NATIVE_OPEN_METHOD:
        return _native_financial_metrics(spec, policy, risk_price, account)
    require(terms is None or terms.prior_fee_bound_cash is not None, 'FEE_ESTIMATE_UNAVAILABLE',
        'Legacy all-in fee methods cannot consume an unknown prior fee bound.')
    with localcontext() as context:
        context.prec = 160
        attempts = spec.order_policy.max_attempts if policy.method in {"PAPER_MODEL_ESTIMATE", "NATIVE_OPEN_REGISTERED_FEES", "NATIVE_OPEN_PROFILE_FEE_ESTIMATE"} else (terms.opening_attempts if terms else 1)
        fees = decimal_value(policy.opening_fee_cash) * attempts + decimal_value(policy.closing_fee_cash)
        if terms and policy.method not in {"PAPER_MODEL_ESTIMATE", "NATIVE_OPEN_REGISTERED_FEES", "NATIVE_OPEN_PROFILE_FEE_ESTIMATE"}:
            fees = max(fees, decimal_value(terms.prior_fee_bound_cash) + decimal_value(policy.opening_fee_cash))
        elif terms:
            require(decimal_value(terms.prior_fee_bound_cash) <= fees,
                    "PAPER_MODEL_FEE_RESERVE_EXCEEDED", "Prior modeled fees exceed the frozen all-attempt reserve.")
        payoff = expiry_risk(spec.legs, entry_signed_price=decimal_string(risk_price), groups=spec.groups,
            total_fee_bound_cash=decimal_string(fees))
        require(not payoff.unbounded and payoff.max_loss_cash is not None, "UNBOUNDED_RISK", "Opening risk must be bounded.")
        cashflow = -risk_price * spec.groups * spec.legs[0].contract.multiplier
        collateral = cash_secured_put_collateral(spec.legs, spec.groups)
        assignment_cash = max(decimal_value(policy.assignment_cash_requirement), collateral)
        cash = max(decimal_value(policy.required_cash_bound), max(0, -cashflow) + assignment_cash + fees)
        bp = max(decimal_value(policy.required_buying_power_bound), payoff.max_loss_cash, collateral)
        incremental = max(decimal_value(policy.incremental_risk_cash_bound), payoff.max_loss_cash)
        require(incremental <= decimal_value(spec.risk_policy.max_loss_cash) and bp <= decimal_value(spec.risk_policy.max_bp_claim),
                "PLAN_RISK_LIMIT_EXCEEDED", "Estimated loss or buying power exceeds the confirmed limits.")
        require(assignment_cash <= decimal_value(spec.risk_policy.assignment_cash_bound),
                "ASSIGNMENT_CASH_EXCEEDED", "Interim delivery funding exceeds the confirmed assignment bound.")
        require(account.observation.option_buying_power is not None and bp <= decimal_value(account.observation.option_buying_power)
                and cash <= decimal_value(account.observation.cash_available),
                "ACCOUNT_BP_EXCEEDED", "Current account funds cannot cover this opening.")
    return dict(entry_cashflow=decimal_string(cashflow),
        total_fee_bound_cash=decimal_string(fees), max_loss_cash=decimal_string(payoff.max_loss_cash),
        required_cash=decimal_string(cash), required_buying_power=decimal_string(bp), incremental_max_loss_cash=decimal_string(incremental),
        assignment_cash_requirement=decimal_string(assignment_cash))


def _native_financial_metrics(spec, policy, risk_price, account):
    """Gross price/funding checks plus a directly observed OPEN estimate only.

    Missing fees are excluded from arithmetic and remain explicitly unknown in
    the result. No amount here purports to cover future closing costs or net PnL.
    """
    with localcontext() as context:
        context.prec = 160
        payoff = expiry_risk(spec.legs, entry_signed_price=decimal_string(risk_price), groups=spec.groups)
        require(not payoff.unbounded and payoff.max_loss_cash is not None,
            'UNBOUNDED_RISK', 'Opening price exposure must be bounded.')
        gross = payoff.max_loss_cash
        reported_loss = gross
        cashflow = -risk_price * spec.groups * spec.legs[0].contract.multiplier
        collateral = cash_secured_put_collateral(spec.legs, spec.groups)
        assignment_cash = max(decimal_value(policy.assignment_cash_requirement), collateral)
        price_cash = max(0, -cashflow) + assignment_cash
        if policy.opening_fee_cash is not None:
            reported_loss += decimal_value(policy.opening_fee_cash)
            price_cash += decimal_value(policy.opening_fee_cash)
        cash = max(decimal_value(policy.required_cash_bound), price_cash)
        bp = max(decimal_value(policy.required_buying_power_bound), reported_loss, collateral)
        incremental = max(decimal_value(policy.incremental_risk_cash_bound), reported_loss)
        require(incremental <= decimal_value(spec.risk_policy.max_loss_cash) and bp <= decimal_value(spec.risk_policy.max_bp_claim),
            'PLAN_RISK_LIMIT_EXCEEDED', 'Gross price risk and directly reported opening costs exceed confirmed limits.')
        require(assignment_cash <= decimal_value(spec.risk_policy.assignment_cash_bound),
            'ASSIGNMENT_CASH_EXCEEDED', 'Interim delivery funding exceeds the confirmed assignment bound.')
        require(account.observation.option_buying_power is not None and bp <= decimal_value(account.observation.option_buying_power)
            and cash <= decimal_value(account.observation.cash_available),
            'ACCOUNT_BP_EXCEEDED', 'Current account funds cannot cover gross opening funding and reported costs.')
    return dict(entry_cashflow=decimal_string(cashflow), total_fee_bound_cash=None,
        max_loss_cash=decimal_string(gross), gross_max_loss_cash=decimal_string(gross),
        broker_reported_opening_fee_cash=policy.opening_fee_cash,
        fee_coverage='BROKER_OPEN_ESTIMATE_FUTURE_FEES_UNKNOWN', required_cash=decimal_string(cash),
        required_buying_power=decimal_string(bp), incremental_max_loss_cash=decimal_string(incremental),
        assignment_cash_requirement=decimal_string(assignment_cash))


def retained_financial_metrics(evidence):
    """Recheck retained math and scope, without issuing today's entry approval."""
    request=evidence.request
    spec=request.spec
    market=evidence.market
    policy=evidence.policy
    now=utc_datetime(evidence.evaluated_at)
    require(market.query.context==evidence.account.observation.execution_target==policy.context==request.context
        and market.query.legs==spec.legs and market.query.bindings==spec.bindings
        and evidence.calendar.query.context==request.context and evidence.calendar.query.legs==spec.legs
        and evidence.calendar.query.bindings==spec.bindings
        and policy.plan_hash==content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        'EXPOSURE_ESTIMATE_INVALID','Historical financial evidence differs from its exact scope.')
    terms=request.replacement
    price=decimal_value(terms.signed_limit if terms else spec.order_policy.entry_signed_limit)
    risk_price=decimal_value(terms.conservative_price) if terms else price
    if evidence.model is not None:
        ceiling=evidence.model.price(request,market,policy,now=now)
        if terms is None:
            price=ceiling
    greeks=portfolio_greeks(spec.legs,{leg.leg_id:spec.groups*leg.ratio for leg in spec.legs},market.quotes,
        now=now,max_age_ms=spec.entry_policy.max_quote_age_ms,max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
    return OptionEntryMetrics(signed_entry_price=decimal_string(price),**_financial_metrics(spec,policy,risk_price,terms,evidence.account),
        delta_shares=decimal_string(greeks.delta_shares),gamma_shares_per_dollar=decimal_string(greeks.gamma_shares_per_dollar),
        vega_cash_per_vol_point=decimal_string(greeks.vega_cash_per_vol_point),theta_cash_per_day=decimal_string(greeks.theta_cash_per_day))


class OptionEntryEvidence(EvidenceModel):
    request: OptionEntryRequest
    account: AccountEvidenceSnapshot
    market: OptionMarketEvidence
    calendar: OptionMarketCalendarEvidence
    policy: OptionEntryPolicyEvidence
    metrics: OptionEntryMetrics
    evaluated_at: str
    expires_at: str
    evidence_hash: Hash
    model: OptionModelEntryEvidence | None = None
    underlying: UnderlyingSnapshot | None = None
    closed_bars: UnderlyingHistoryPage | None = None

    @model_serializer(mode="wrap")
    def preserve_quote_entry(self, handler):
        wire=handler(self)
        if self.underlying is None: wire.pop("underlying", None)
        if self.closed_bars is None: wire.pop('closed_bars',None)
        if self.model is None:
            wire.pop("model",None)
        return wire

    @model_validator(mode="after")
    def verify(self, info: ValidationInfo):
        now = utc_datetime(self.evaluated_at)
        calculated=(retained_financial_metrics(self) if (info.context or {}).get('closed_archive_financial_evidence') is True
            else assess_entry(self.request, self.account, self.market, self.calendar, self.policy, now=now,model=self.model,underlying=self.underlying,closed_bars=self.closed_bars))
        require(self.metrics == calculated,
                "EXPOSURE_ESTIMATE_INVALID", "Entry calculations differ from their retained inputs.")
        expiry = entry_evidence_expiry(self.request, self.account, self.market, self.calendar, self.policy,self.model,self.underlying,self.closed_bars)
        require(now < utc_datetime(self.expires_at) <= expiry, "EXPOSURE_ESTIMATE_EXPIRED", "Risk evidence validity was extended.")
        require(self.evidence_hash == digest(self.model_dump(mode="json", exclude={"evidence_hash"})),
                "CONTENT_HASH_CONFLICT", "Risk evidence contents changed.")
        return self


class OptionEntryDecision(EvidenceModel):
    request_hash: Hash
    allowed: bool
    reasons: list[Identifier]
    evidence: OptionEntryEvidence | None

    @model_validator(mode="after")
    def status(self):
        require(self.allowed == (self.evidence is not None and not self.reasons), "EXPOSURE_ESTIMATE_INVALID", "Decision and evidence disagree.")
        require(self.allowed or bool(self.reasons), "EXPOSURE_ESTIMATE_INVALID", "A blocked decision requires a reason.")
        if self.evidence is not None:
            require(self.request_hash == digest(self.evidence.request.model_dump(mode="json")),
                    "CONTENT_HASH_CONFLICT", "Risk decision belongs to another entry request.")
        return self
