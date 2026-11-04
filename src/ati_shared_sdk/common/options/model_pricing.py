"""V9.2 T03/T05 research pricing; model values never grant execution authority."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext, getcontext
from functools import lru_cache
import json
from .symbols import UnderlyingSymbol
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from .canonical import canonical_bytes, decimal_string, decimal_value as D, digest, utc_datetime
from .economics import conservative_limit, expiry_risk, signed_net
from .errors import OptionDomainError, require
from .semantics import validate_legs
from .valuation import OptionValuationRequest, ValuationModel, value_option
from .stress_pricing import StressScenarioCap, stress_cap_limit

PRICING_VERSION = "model-pricing/1"
REPORT_UNIT = Decimal("0.000000000001")


class ResearchUnderlyingQuote(ValuationModel):
    underlying: UnderlyingSymbol
    bid: str
    ask: str
    as_of: str
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def valid(self):
        require(0 < D(self.bid) <= D(self.ask), "UNDERLYING_QUOTE_INVALID", "Positive uncrossed underlying quote required.")
        utc_datetime(self.as_of)
        return self


class UnderlyingThreshold(ValuationModel):
    level: str
    direction: Literal["AT_OR_BELOW", "AT_OR_ABOVE"]
    valid_from: str
    valid_until: str

    @model_validator(mode="after")
    def valid(self):
        require(D(self.level) > 0 and utc_datetime(self.valid_from) < utc_datetime(self.valid_until),
                "UNDERLYING_TRIGGER_INVALID", "Positive threshold and fixed validity window required.")
        return self


class TargetProfitCap(ValuationModel):
    target_prices: list[str] = Field(min_length=1, max_length=3)
    iv_shift_decimal: str
    minimum_profit_cash: str
    round_trip_fee_bound_cash: str
    exit_spread_bound_cash: str
    cash_basis: Literal["TOTAL_GROUPS"] = "TOTAL_GROUPS"

    @model_validator(mode="after")
    def valid(self):
        require(all(D(price) > 0 for price in self.target_prices), "MODEL_PRICE_INVALID", "Target prices must be positive.")
        require(all(D(value) >= 0 for value in (self.minimum_profit_cash, self.round_trip_fee_bound_cash,
                                              self.exit_spread_bound_cash)),
                "TARGET_PROFIT_INPUT_INVALID", "Profit and round-trip cost bounds must be nonnegative total-group cash.")
        D(self.iv_shift_decimal)
        return self


class ModelResearchInputs(ValuationModel):
    underlying_quote: ResearchUnderlyingQuote
    valuations: list[OptionValuationRequest] = Field(min_length=1, max_length=4)
    threshold: UnderlyingThreshold | None = None
    profit_cap: TargetProfitCap | None = None
    stress_cap: StressScenarioCap | None = None

    @model_serializer(mode='wrap')
    def wire(self,handler):
        result=handler(self)
        if self.stress_cap is None:result.pop('stress_cap',None)
        return result

    @model_validator(mode="after")
    def identities(self):
        require(len({item.contract.contract_id for item in self.valuations}) == len(self.valuations),
                "MODEL_INPUT_CONFLICT", "One valuation input per exact contract is required.")
        return self


def threshold_limit(legs, prices, spreads, *, adverse_buffer, net_tick, maximum_signed_debit):
    """T03 adds adverse half-spreads once, then intersects the user cap."""
    with localcontext() as arithmetic:
        arithmetic.prec = 160
        identifiers = {leg.contract.contract_id for leg in legs}
        require(set(prices) == set(spreads) == identifiers, "MODEL_CONTRACT_MISMATCH", "Every exact leg needs a price and spread.")
        require(D(adverse_buffer) >= 0 and all(D(spreads[leg.contract.contract_id]) >= 0 for leg in legs),
                "PRICE_INPUT_INVALID", "Adverse buffers and per-leg spreads must be nonnegative.")
        model_debit = signed_net(legs, prices)
        half_spread = sum((abs(leg.ratio) * D(spreads[leg.contract.contract_id]) / 2 for leg in legs), Decimal(0))
        limit = conservative_limit(decimal_string(min(model_debit + half_spread + D(adverse_buffer),
                                                     D(maximum_signed_debit))), net_tick)
        return dict(model_signed_debit=decimal_string(model_debit),
                    adverse_half_spread=decimal_string(half_spread.quantize(REPORT_UNIT, rounding=ROUND_CEILING)),
                    entry_signed_limit=decimal_string(limit))


def profit_cap_limit(legs, prices, *, groups, terms, net_tick, maximum_signed_debit):
    """T05 cash uses each leg's multiplier before any net-price conversion."""
    require(type(groups) is int and groups > 0, "QUANTITY_INVALID", "Positive fixed groups required.")
    require(len({leg.contract.multiplier for leg in legs}) == 1,
            "NET_PRICE_MULTIPLIER_UNSUPPORTED", "Unequal multipliers cannot be converted into a native net price.")
    validate_legs([leg.model_dump(mode="json") for leg in legs])
    require(set(prices) == {leg.contract.contract_id for leg in legs}, "MODEL_CONTRACT_MISMATCH", "Every exact leg needs a target premium.")
    signed_net(legs, prices)  # Validate individual premiums before cash multiplication.
    with localcontext() as arithmetic:
        arithmetic.prec = 160
        liquidation = groups * sum((leg.ratio * D(prices[leg.contract.contract_id]) * leg.contract.multiplier
                                   for leg in legs), Decimal(0)) - D(terms.exit_spread_bound_cash)
        cap = liquidation - D(terms.minimum_profit_cash) - D(terms.round_trip_fee_bound_cash)
        net_cap = cap / (groups * legs[0].contract.multiplier)
        limit = conservative_limit(decimal_string(min(net_cap, D(maximum_signed_debit))), net_tick)
        # Reject impossible signs/payoff limits rather than clamping a cap to zero.
        points = sorted({Decimal(0), *(D(leg.contract.strike) for leg in legs)})
        payoff = [sum((leg.ratio * max(Decimal(0), spot - D(leg.contract.strike) if leg.contract.right == "C"
                                      else D(leg.contract.strike) - spot) for leg in legs), Decimal(0)) for spot in points]
        tail = sum(leg.ratio for leg in legs if leg.contract.right == "C")
        lower, upper = min(payoff), max(payoff)
        feasible = (limit > 0 if lower >= 0 else limit < 0 if upper <= 0 and tail == 0 else True)
        require(feasible and (tail < 0 or limit >= lower) and (tail > 0 or limit <= upper),
                "TARGET_PRICE_INFEASIBLE", "The target profit cap lies outside the structure's signed payoff bounds.")
        return dict(target_liquidation_cash=decimal_string(liquidation), maximum_entry_cash=decimal_string(cap),
                    maximum_entry_signed_debit=decimal_string(net_cap.quantize(REPORT_UNIT, rounding=ROUND_FLOOR)),
                    entry_signed_limit=decimal_string(limit),
                    cash_basis="TOTAL_GROUPS", groups=groups)


def calculate_research_proposals(legs, inputs, *, valuation_at, target_at, groups, net_tick,
                                 maximum_signed_debit, adverse_buffer, spreads, max_age_ms, max_leg_skew_ms,
                                 total_fee_bound_cash="0"):
    """Calculate fixed research inputs; cached arithmetic grants no authority."""
    # The same retained model proof is independently verified by Risk, Options,
    # Orders and Runner. Reuse only its pure arithmetic, never current authority
    # or freshness. Every explicit input and arithmetic context is part of the key.
    wire = canonical_bytes(dict(legs=[leg.model_dump(mode='json') for leg in legs],
        inputs=inputs.model_dump(mode='json'), valuation_at=valuation_at, target_at=target_at,
        groups=groups, net_tick=net_tick, maximum_signed_debit=maximum_signed_debit,
        adverse_buffer=adverse_buffer, spreads=spreads, max_age_ms=max_age_ms,
        max_leg_skew_ms=max_leg_skew_ms, total_fee_bound_cash=total_fee_bound_cash))
    if len(wire) > 65536:
        return _calculate_research_proposals(legs, inputs, valuation_at=valuation_at, target_at=target_at,
            groups=groups, net_tick=net_tick, maximum_signed_debit=maximum_signed_debit,
            adverse_buffer=adverse_buffer, spreads=spreads, max_age_ms=max_age_ms,
            max_leg_skew_ms=max_leg_skew_ms, total_fee_bound_cash=total_fee_bound_cash)
    context = getcontext()
    arithmetic = (context.prec, context.rounding, context.Emin, context.Emax, context.clamp,
        tuple(sorted((str(signal), enabled) for signal, enabled in context.traps.items())))
    return json.loads(_cached_proposals(wire, arithmetic))


@lru_cache(maxsize=128)
def _cached_proposals(wire, arithmetic):
    from .models import EconomicLeg
    values = json.loads(wire)
    legs = [EconomicLeg.model_validate(leg) for leg in values.pop('legs')]
    inputs = ModelResearchInputs.model_validate(values.pop('inputs'))
    return canonical_bytes(_calculate_research_proposals(legs, inputs, **values))


def _calculate_research_proposals(legs, inputs, *, valuation_at, target_at, groups, net_tick,
                                 maximum_signed_debit, adverse_buffer, spreads, max_age_ms, max_leg_skew_ms,
                                 total_fee_bound_cash="0"):
    """Price supplied, provenance-bearing research inputs against fixed Local legs.

    Source entitlement/certification is not established by this calculation.
    Even converged proposals stay unavailable for adoption or broker execution.
    """
    validate_legs([leg.model_dump(mode="json") for leg in legs])
    require(type(groups) is int and groups > 0, "QUANTITY_INVALID", "Positive fixed groups required.")
    require(inputs.underlying_quote.underlying == legs[0].contract.underlying,
            "MODEL_CONTRACT_MISMATCH", "Underlying observation must match the retained basket.")
    now = utc_datetime(valuation_at)
    requests = {item.contract.contract_id: item for item in inputs.valuations}
    require(set(requests) == {leg.contract.contract_id for leg in legs},
            "MODEL_CONTRACT_MISMATCH", "Research inputs must cover exactly the retained basket.")
    spot = (D(inputs.underlying_quote.bid) + D(inputs.underlying_quote.ask)) / 2
    quote_at = utc_datetime(inputs.underlying_quote.as_of)
    require(0 <= (now - quote_at).total_seconds() * 1000 <= max_age_ms,
            "UNDERLYING_QUOTE_STALE", "Underlying input is stale or in the future.")
    current, base = [], {}
    budget = (min(Decimal(200), *(D(item.tolerance.risk_budget_cash) for item in requests.values())) / len(legs)).quantize(
        REPORT_UNIT, rounding=ROUND_FLOOR)
    for leg in legs:
        request = requests[leg.contract.contract_id]
        require(request.contract == leg.contract and utc_datetime(request.target_at) == utc_datetime(request.valuation_at),
                "MODEL_CONTRACT_MISMATCH", "Base valuation must retain the exact contract and current pricing clock.")
        require(D(request.underlying_price) == spot and request.iv_as_of is not None,
                "MODEL_INPUT_UNQUALIFIED", "Every leg needs the same observed underlying mid and timed IV.")
        known, iv_at = utc_datetime(request.valuation_at), utc_datetime(request.iv_as_of)
        require(0 <= (now - known).total_seconds() * 1000 <= max_age_ms
                and 0 <= (now - iv_at).total_seconds() * 1000 <= max_age_ms
                and abs((iv_at - quote_at).total_seconds()) * 1000 <= max_leg_skew_ms,
                "MODEL_INPUT_STALE", "Model and quote inputs exceed the fixed age/skew limits.")
        values = dict(request.model_dump(mode="json"), valuation_at=valuation_at, target_at=valuation_at,
                      compute_greeks=False, tolerance=dict(net_tick=net_tick,
                          risk_budget_cash=decimal_string(budget), contract_quantity=abs(leg.ratio) * groups))
        base[leg.contract.contract_id] = OptionValuationRequest.model_validate(values)
        result = value_option(base[leg.contract.contract_id])
        current.append(dict(leg_id=leg.leg_id, contract_id=leg.contract.contract_id,
                            model_price=result.fair_price, valuation=result.model_dump(mode="json")))
    variants = []
    for kind, terms in (("T03", inputs.threshold), ("T05", inputs.profit_cap)):
        reasons, scenario_rows, calculation, trigger_met = [], [], None, None
        try:
            require(terms is not None, "UNDERLYING_TRIGGER_MISSING" if kind == "T03" else "TARGET_PROFIT_INPUT_MISSING",
                    "Supply the original template's explicit research terms.")
            require(target_at is not None and now < utc_datetime(target_at), "TARGET_EXPIRED", "A future fixed target is required.")
            require(all(utc_datetime(target_at) <= utc_datetime(item.last_trade_at) for item in base.values()),
                    "VIEW_TARGET_OUTSIDE_CONTRACT", "Target exceeds a leg's fixed last-trade time.")
            if kind == "T03":
                require(utc_datetime(terms.valid_until) <= utc_datetime(target_at),
                        "UNDERLYING_TRIGGER_INVALID", "Trigger validity cannot extend past the fixed target.")
                require(now < utc_datetime(terms.valid_until), "TRIGGER_EXPIRED", "The fixed trigger validity has expired.")
                trigger_met = (utc_datetime(terms.valid_from) <= now < utc_datetime(terms.valid_until)
                               and (spot <= D(terms.level) if terms.direction == "AT_OR_BELOW" else spot >= D(terms.level)))
                scenarios = [(terms.level, valuation_at, "0")]
            else:
                scenarios = [(price, target_at, terms.iv_shift_decimal) for price in sorted(set(terms.target_prices), key=D)]
            for price, at, shift in scenarios:
                prices, evidence = {}, []
                for leg in legs:
                    request = base[leg.contract.contract_id]
                    require(request.sigma is not None, "IV_INPUT_UNAVAILABLE", "Each leg needs explicit model IV.")
                    scenario = OptionValuationRequest.model_validate(dict(request.model_dump(mode="json"),
                        underlying_price=price, target_at=at, sigma=decimal_string(D(request.sigma) + D(shift))))
                    result = value_option(scenario)
                    converged = result.convergence == "CONVERGED" and not result.reason_codes
                    at_expiry = result.convergence == "EXPIRED" and utc_datetime(at) == utc_datetime(request.last_trade_at)
                    require(converged or at_expiry, result.reason_codes[0] if result.reason_codes else "MODEL_NOT_CONVERGED",
                            "All scenario legs must meet the numerical tolerance.")
                    prices[leg.contract.contract_id] = result.fair_price
                    evidence.append(dict(leg_id=leg.leg_id, **result.model_dump(mode="json")))
                value = (threshold_limit(legs, prices, spreads, adverse_buffer=adverse_buffer, net_tick=net_tick,
                                        maximum_signed_debit=maximum_signed_debit) if kind == "T03" else
                         profit_cap_limit(legs, prices, groups=groups, terms=terms, net_tick=net_tick,
                                          maximum_signed_debit=maximum_signed_debit))
                scenario_rows.append(dict(underlying_price=price, target_at=at, iv_shift_decimal=shift,
                                          calculation=value, legs=evidence))
            calculation = min((item["calculation"] for item in scenario_rows), key=lambda item:D(item["entry_signed_limit"]))
        except OptionDomainError as exc:
            reasons.append(exc.code)
        fee_bound = (terms.round_trip_fee_bound_cash if kind == "T05" and terms else total_fee_bound_cash)
        risk = expiry_risk(legs, entry_signed_price=calculation["entry_signed_limit"], groups=groups,
                           total_fee_bound_cash=fee_bound) if calculation else None
        variants.append(dict(variant_id=kind, calculation_available=calculation is not None,
            entry_signed_limit=calculation["entry_signed_limit"] if calculation else None,
            calculation=calculation, trigger_met=trigger_met, scenarios=scenario_rows,
            expiry_risk_cash=(dict(max_loss_cash=decimal_string(risk.max_loss_cash) if risk.max_loss_cash is not None else None,
                                  unbounded=risk.unbounded, assumed_fee_bound_cash=fee_bound) if risk else None),
            spec=None, available=False, research_only=True, requires_model=True,
            valuation_at=valuation_at, target_at=target_at, reason_codes=sorted(set(reasons))))
    if inputs.stress_cap is not None:
        terms=inputs.stress_cap
        reasons=[];calculation=None;scenario_rows=[];risk=None
        try:
            require(target_at is not None,'TARGET_AT_MISSING','A fixed stress horizon is required.')
            require(D(terms.round_trip_fee_bound_cash)>=D(total_fee_bound_cash),'STRESS_FEE_BOUND_TOO_SMALL','Stress fees must cover the independent round-trip bound.')
            calculation,scenario_rows=stress_cap_limit(legs,base,terms,valuation_at=valuation_at,target_at=target_at,
                groups=groups,net_tick=net_tick,maximum_signed_debit=maximum_signed_debit)
            risk=expiry_risk(legs,entry_signed_price=calculation['entry_signed_limit'],groups=groups,total_fee_bound_cash=terms.round_trip_fee_bound_cash)
            require(not risk.unbounded,'UNBOUNDED_RISK','Stress sampling cannot replace bounded expiry risk.')
        except OptionDomainError as exc:
            reasons.append(exc.code)
        variants.append(dict(variant_id='T06',calculation_available=calculation is not None and not reasons,
            entry_signed_limit=calculation['entry_signed_limit'] if calculation is not None else None,
            calculation=calculation,scenarios=scenario_rows,spec=None,available=False,research_only=True,requires_model=True,
            expiry_risk_cash=dict(max_loss_cash=decimal_string(risk.max_loss_cash) if risk.max_loss_cash is not None else None,
                unbounded=risk.unbounded,assumed_fee_bound_cash=terms.round_trip_fee_bound_cash) if risk is not None else None,
            valuation_at=valuation_at,target_at=target_at,reason_codes=reasons))
    return dict(algorithm_version=PRICING_VERSION, inputs_hash=digest(inputs.model_dump(mode="json")),
                input_basis="DECLARED_RESEARCH_INPUTS", research_only=True, execution_authority=False,
                assumption_flags=["MODEL_VALUES_ARE_NOT_EXECUTABLE_QUOTES", "CONDITIONAL_SCENARIOS_NOT_PROBABILITIES",
                                  "TARGET_POINTS_DO_NOT_PROVE_CONTINUOUS_RANGE_BOUNDS", "DERIVED_REPORT_BOUNDS_ROUNDED_CONSERVATIVELY_12DP"],
                price_layers=current, variants=variants)
