"""Exact native OPEN funding plus independently configured profile fee estimates.

This PAPER estimate preserves every source and never invents a CLOSE what-if.
Unknown fee components cannot create a funding policy. Short-leg funding still
requires the original native OPEN margin observation and the normal Risk gates.
"""
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, localcontext
from typing import Literal

from pydantic import model_validator
from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options import OptionExecutionRequest, OrderPreview

from .account_evidence import EvidenceModel
from .canonical import decimal_string as S, decimal_value as D, digest, utc_datetime, utc_string
from .contract import content_hash
from .economics import execution_legs, expiry_risk, quote_value
from .errors import require, OptionDomainError
from .ibkr_fees import IBKROptionFeeProfileSource, IBKROptionFeeEstimate, replay as replay_fees
from .market import OptionMarketEvidence
from .market_calendar import OptionMarketCalendarEvidence
from .market_reads import market_scope
from .models import OptionExecutionSpec
from .paper_entry_model import _native
from .premium_income import cash_secured_put_collateral
from .schedule import entry_day, matches_holding_window
from .semantics import SUPPORTED_STRUCTURES, structure_family
from ..broker.options_validation import scope_of, validate_read_response

PROFILE_FEE_METHOD = 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE'


def validate_profile_fee_scope(spec):
    spec = OptionExecutionSpec.model_validate(spec)
    require(spec.execution_target.broker == 'IBKR' and spec.execution_target.environment == 'PAPER',
        'PROFILE_FEE_SCOPE_UNSUPPORTED', 'This fee/funding estimate is restricted to current IBKR PAPER.')
    require(1 <= len(spec.legs) <= 3 and structure_family([x.model_dump(mode='json') for x in spec.legs]) in SUPPORTED_STRUCTURES
        and spec.exit_policy.overnight in {'DENY', 'HOLD_TO_DEADLINE'} and not spec.order_policy.normal_leg_fallback
        and spec.algorithm_versions.entry != 'option-entry-model-1.0.0',
        'PROFILE_FEE_SCOPE_UNSUPPORTED', 'Use a supported native1–3-leg intraday fixed-price structure.')
    payoff = expiry_risk(spec.legs, entry_signed_price=spec.order_policy.entry_signed_limit, groups=spec.groups)
    require(not payoff.unbounded and payoff.max_loss_cash is not None,
        'UNBOUNDED_RISK', 'The fee source cannot authorize unbounded economic exposure.')
    return spec


class NativeOpenProfileFeeEvidence(EvidenceModel):
    schema_version: Literal['native-open-profile-fees.v1'] = 'native-open-profile-fees.v1'
    coverage: Literal['PAPER_PROFILE_ESTIMATE_NOT_BROKER_FEE_GUARANTEE'] = 'PAPER_PROFILE_ESTIMATE_NOT_BROKER_FEE_GUARANTEE'
    purpose: Literal['ENTRY', 'PLAN_REVIEW'] = 'ENTRY'
    spec: OptionExecutionSpec
    calendar: OptionMarketCalendarEvidence
    market: OptionMarketEvidence
    opening_request: dict
    opening_preview: dict
    profile_source: IBKROptionFeeProfileSource
    opening_fee_estimate: IBKROptionFeeEstimate
    closing_fee_estimate: IBKROptionFeeEstimate
    closing_price_basis: Literal['CURRENT_NATIVE_BBO', 'DECLARED_LEG_STOP'] = 'CURRENT_NATIVE_BBO'

    def replay(self):
        spec = validate_profile_fee_scope(self.spec)
        target = spec.execution_target
        native = _native(self.opening_request, OptionExecutionRequest)
        preview = _native(self.opening_preview, OrderPreview)
        market, calendar = self.market, self.calendar
        plan_hash = content_hash('OptionExecutionSpec', spec.model_dump(mode='json'))
        with localcontext() as context:
            context.prec = 160
            ceiling = D(spec.order_policy.entry_signed_limit) + D(spec.order_policy.max_adverse_slippage)
        require(scope_of(native) == market_scope(target) and native.plan_hash == plan_hash
            and native.groups == spec.groups and native.order_type == 'LMT' and native.tif == 'DAY'
            and native.max_slippage == '0' and D(native.signed_limit) == ceiling
            and native.authorization_ref == 'BROKER_PREVIEW_NO_EXECUTION_AUTHORITY',
            'PROFILE_FEE_OPEN_MISMATCH', 'An independently accepted exact native OPEN what-if is mandatory.')
        expected = execution_legs(spec.legs, 'OPEN')
        bindings = {b.leg_id: b for b in spec.bindings}
        require(len(native.legs) == len(expected), 'PROFILE_FEE_OPEN_MISMATCH', 'Native OPEN changed the economic vector.')
        for observed, leg in zip(native.legs, expected):
            binding = bindings[leg.leg_id]
            require(observed.leg_id == leg.leg_id and observed.side == leg.side
                and observed.position_effect == 'OPEN' and observed.ratio == leg.ratio_qty
                and observed.binding.canonical_id == leg.contract_id
                and observed.binding.adapter_id == 'ibkr_paper'
                and observed.binding.broker_contract_id == binding.provider_contract_id
                and observed.binding.local_symbol == binding.local_symbol
                and observed.binding.exchange == binding.exchange
                and utc_datetime(observed.binding.qualified_at) <= utc_datetime(preview.observed_at),
                'PROFILE_FEE_OPEN_MISMATCH', 'The OPEN observation must retain every actual qualified direction and ratio.')
        validate_read_response(native, preview, adapter_id='ibkr_paper')
        require(preview.source == 'BROKER_WHAT_IF' and preview.currency == 'USD'
            and preview.native_costs is not None and preview.native_costs.observed_at == preview.observed_at
            and preview.native_costs.currency in {'', 'USD'}
            and utc_datetime(preview.observed_at) < utc_datetime(native.valid_until),
            'PROFILE_FEE_OPEN_MISMATCH', 'The original actual OPEN response and native observation binding are required.')
        try:
            preview.native_costs.require_request(native)
        except BrokerContractError as exc:
            raise OptionDomainError('PROFILE_FEE_OPEN_MISMATCH', 'Native OPEN costs belong to another request.') from exc
        require(preview.required_buying_power_cash is not None or all(x.ratio > 0 for x in spec.legs),
            'NATIVE_MARGIN_UNAVAILABLE', 'Every spread or short entry still requires actual native OPEN margin.')
        require(self.profile_source.context == target,
            'FEE_PROFILE_SOURCE_INVALID', 'Fee configuration belongs to another currently bound account/profile.')
        route = self.profile_source.config.routing
        require(all(x.binding.exchange == ('SMART' if route == 'SMART' else self.profile_source.config.direct_venue) for x in native.legs),
            'FEE_PROFILE_ROUTE_MISMATCH', 'Declared fee routing differs from the exact native OPEN route.')
        require(market.query.context == target and market.query.legs == spec.legs and market.query.bindings == spec.bindings
            and (market.query.purpose == 'ENTRY' and market.executable and not market.quality_reasons
                if self.purpose == 'ENTRY' else market.query.purpose in {'ENTRY', 'RESEARCH'})
            and market.recovery_context is None,
            'PROFILE_FEE_QUOTE_INVALID', 'Fee estimates require exact actual executable quote sources, not research references.')
        source_times = [utc_datetime(preview.observed_at)]
        source_times.extend(utc_datetime(q.as_of) for q in market.quotes)
        source_times.extend(utc_datetime(q.greeks_as_of) for q in market.quotes if q.greeks_as_of is not None)
        oldest = min(source_times)
        cohort_at = max(utc_datetime(preview.observed_at), utc_datetime(market.observed_at),
            utc_datetime(calendar.calendar['observed_at']))
        prices = quote_value(spec.legs, market.quotes, now=cohort_at, purpose='ENTRY',
            max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
            allowed_sources=frozenset({('IBKR', market.feed)}), execution_target=target)
        require(prices.value is not None and not prices.reasons,
            'PROFILE_FEE_QUOTE_INVALID', 'Original actual BBO sources must remain fresh and coherent.')
        day = entry_day(spec, cohort_at, review=True)
        require(calendar.query.context == target and calendar.query.legs == spec.legs
            and calendar.query.bindings == spec.bindings and calendar.query.trade_date == day
            and not calendar.reason_codes and calendar.entry_deadline is not None and calendar.due_at is not None
            and cohort_at < utc_datetime(calendar.entry_deadline) and cohort_at < utc_datetime(calendar.expires_at)
            and matches_holding_window(spec, calendar),
            'PROFILE_FEE_CALENDAR_INVALID', 'The current exact native holding window must cover this estimate.')
        by_contract = {q.contract_id: q for q in market.quotes}
        stops = {x.leg_id: x.stop for x in (spec.exit_policy.rule.leg_prices or [])} if spec.exit_policy.rule is not None else {}
        for index, value in enumerate((self.opening_fee_estimate, self.closing_fee_estimate)):
            result = replay_fees(value)
            query = result.query
            require(result.config == self.profile_source.config and result.config_hash == self.profile_source.config_hash
                and query.legs == spec.legs and query.groups == spec.groups and query.trade_date == day
                and query.action == ('OPEN' if index == 0 else 'CLOSE')
                and query.attempts == (1 if index == 0 else spec.order_policy.max_attempts)
                and query.venue in {None, self.profile_source.config.direct_venue},
                'PROFILE_FEE_ESTIMATE_MISMATCH', 'Both side-specific estimates must retain this exact sourced profile and economic request.')
            premiums = {x.leg_id: x.premium for x in query.premiums}
            for leg in spec.legs:
                quote = by_contract[leg.contract.contract_id]
                if index == 1 and self.closing_price_basis == 'DECLARED_LEG_STOP':
                    require(leg.leg_id in stops, 'PROFILE_FEE_ESTIMATE_MISMATCH',
                        'A closing scenario needs the original independently declared per-leg stop; net prices are not split.')
                    price = stops[leg.leg_id]
                else:
                    buy = leg.ratio > 0 if index == 0 else leg.ratio < 0
                    price = quote.ask if buy else quote.bid
                require(price is not None and D(premiums[leg.leg_id]) == D(price),
                    'PROFILE_FEE_ESTIMATE_MISMATCH', 'Side-specific premiums must come from original BBO or retained per-leg stop prices.')
            require(result.complete, 'FEE_ESTIMATE_UNAVAILABLE',
                'The current profile has unknown fee components; partial research subtotals do not grant entry.')
        with localcontext() as context:
            context.prec = 160
            # Do not fund an order by assuming a future exchange rebate.
            fee_values = [sum((max(Decimal('0'), D(c.cash)) for c in value.components), Decimal('0'))
                .quantize(Decimal('0.01'), rounding=ROUND_CEILING)
                for value in (self.opening_fee_estimate, self.closing_fee_estimate)]
            opening_fee, closing_fees = fee_values
            # An independently observed higher OPEN charge is retained as the
            # opening reserve. It is never copied into the CLOSE estimate.
            native_open_fee = (preview.native_costs.max_cash if preview.native_costs.max_cash is not None
                else preview.estimated_fee_cash)
            if native_open_fee is not None:
                opening_fee = max(opening_fee, D(native_open_fee))
            total = opening_fee * spec.order_policy.max_attempts + closing_fees
            payoff = expiry_risk(spec.legs, entry_signed_price=S(ceiling), groups=spec.groups, total_fee_bound_cash=S(total))
            require(not payoff.unbounded and payoff.max_loss_cash is not None, 'UNBOUNDED_RISK', 'Funding requires a bounded payoff.')
            collateral = cash_secured_put_collateral(spec.legs, spec.groups)
            cash = max(Decimal('0'), ceiling * spec.groups * spec.legs[0].contract.multiplier) + collateral + total
            bp = max(D(preview.required_buying_power_cash) if preview.required_buying_power_cash is not None else Decimal('0'),
                payoff.max_loss_cash, collateral)
        quote_age = timedelta(milliseconds=spec.entry_policy.max_quote_age_ms)
        expires = min(utc_datetime(preview.observed_at) + timedelta(seconds=5), utc_datetime(native.valid_until),
            utc_datetime(market.expires_at), utc_datetime(calendar.expires_at), utc_datetime(calendar.entry_deadline),
            *(utc_datetime(q.as_of) + quote_age for q in market.quotes),
            *(utc_datetime(q.greeks_as_of) + quote_age for q in market.quotes if q.greeks_as_of is not None))
        require(cohort_at < expires, 'EXPOSURE_ESTIMATE_EXPIRED',
            'Original native OPEN5s and actual quote3s windows must overlap; fee calculation cannot renew them.')
        return dict(context=target, plan_hash=plan_hash, policy_id='ibkr-paper-native-profile-fees',
            revision=self.profile_source.profile_revision, source_ref='profile-fee-'+digest(self.model_dump(mode='json')),
            method=PROFILE_FEE_METHOD, certification=None, required_cash_bound=S(cash),
            required_buying_power_bound=S(bp), incremental_risk_cash_bound=S(payoff.max_loss_cash),
            assignment_cash_requirement=S(collateral), opening_fee_cash=S(opening_fee), closing_fee_cash=S(closing_fees),
            as_of=utc_string(oldest), expires_at=utc_string(expires))

    @model_validator(mode='after')
    def checked(self):
        self.replay()
        return self
