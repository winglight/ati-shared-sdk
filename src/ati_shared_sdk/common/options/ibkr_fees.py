"""Versioned IBKR US option fee estimates, never broker receipts or authority.

Official published charges are conditional on account, route and execution facts.
Unknown components stay unknown; a subtotal never becomes an all-in ceiling.
"""
from datetime import date
from importlib.resources import files
import json
from types import SimpleNamespace
from decimal import Decimal, localcontext, ROUND_CEILING
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .account_evidence import EvidenceModel, Hash
from .canonical import decimal_string as S, decimal_value as D, digest
from .errors import require
from .models import EconomicLeg, ExecutionTarget

SOURCE_VERSION = 'ibkr-us-options/2026-11-14'
COMMISSION_SOURCE = 'https://www.interactivebrokers.com/en/pricing/commissions-options.php'
ORF_SOURCE = 'https://www.interactivebrokers.com/support/faq/content/1112364993'
CustomerClass = Literal['PUBLIC_CUSTOMER', 'PROFESSIONAL_CUSTOMER', 'FIRM', 'BROKER_DEALER', 'MARKET_MAKER', 'UNKNOWN']
ORF = dict(AMEX='0.005', BATS='0.00476', BOX='0.022', CBOE='0.01248', C2='0.01417',
    EDGX='0.00286', EMERALD='0.022', GEMINI='0.011', IEX='0', ISE='0.007', MEMX='0.02',
    MERCURY='0.011', MIAX='0.017', MX2='0.02', BX='0.024', NASDAQOM='0.02',
    PEARL='0.024', PHLX='0.009', ARCA='0.008', SAPPHIRE='0.022')


class IBKROptionFeeConfig(EvidenceModel):
    schema_version: Literal['ibkr-us-options-profile.v1'] = 'ibkr-us-options-profile.v1'
    source_version: str = SOURCE_VERSION
    plan: Literal['UNKNOWN', 'PRO', 'LITE'] = 'UNKNOWN'
    monthly_contracts: int | None = Field(default=None, ge=0, le=2**53-1)
    routing: Literal['SMART', 'DIRECT'] = 'SMART'
    direct_venue: str | None = None
    customer_class: CustomerClass = 'UNKNOWN'
    tax_rate: str | None = None
    introducer_per_contract: str | None = None
    introducer_per_order: str | None = None
    basis: Literal['ESTIMATE'] = 'ESTIMATE'

    @field_validator('tax_rate', 'introducer_per_contract', 'introducer_per_order')
    @classmethod
    def nonnegative_cash(cls, value):
        if value is not None:
            require(D(value) >= 0, 'FEE_CONFIG_INVALID', 'Declared fee inputs cannot be negative.')
            return S(D(value))
        return value

    @model_validator(mode='after')
    def checked(self):
        require(self.tax_rate is None or D(self.tax_rate) <= 1, 'FEE_CONFIG_INVALID',
            'Tax rate is a fraction between0 and1; unknown remains null.')
        require(self.direct_venue is None or self.direct_venue in ORF,
            'FEE_CONFIG_INVALID', 'Select an official listed US options venue.')
        require(self.routing != 'SMART' or self.direct_venue is None, 'FEE_CONFIG_INVALID',
            'SMART routing cannot declare a fixed execution venue.')
        return self


# These symbols are explicitly presented as index/proprietary products in the
# official source tables, whose surcharges are outside this standard scope.
EXCLUDED_INDEX_SYMBOLS = frozenset({'SPX','SPXW','SPESG','SPEQX','OEX','XEO','RUT','RUTW',
    'CBTX','MBTX','VIX','VIXW','XSP','MRUT','DJX','RUI','RLV','RLG','UKXM','FXTM','MGTN','NDX','NQX','XND','RVX'})


def validate_fee_contract_scope(legs):
    for leg in legs:
        contract = leg.contract if hasattr(leg, 'contract') else leg['contract']
        get = lambda name: getattr(contract, name) if hasattr(contract, name) else contract[name]
        require((get('currency'), get('multiplier'), get('exercise_style'), get('settlement'), get('deliverable_id'))
            == ('USD',100,'AMERICAN','PHYSICAL','STANDARD_100_SHARES')
            and get('underlying') not in EXCLUDED_INDEX_SYMBOLS,
            'IBKR_FEE_CONTRACT_SCOPE_UNSUPPORTED',
            'The installed fee model covers standard USD100-share American physical US stock/ETF options; index and nonstandard contracts need their actual fee source.')


class IBKROptionFeePremium(EvidenceModel):
    leg_id: str = Field(min_length=1, max_length=64)
    premium: str

    @field_validator('premium')
    @classmethod
    def premium_cash(cls, value):
        require(D(value) >= 0, 'FEE_QUERY_INVALID', 'Option premium must be a nonnegative USD amount per share.')
        return S(D(value))


class IBKROptionFeeQuery(EvidenceModel):
    legs: list[EconomicLeg] = Field(min_length=1, max_length=4)
    premiums: list[IBKROptionFeePremium] = Field(min_length=1, max_length=4)
    groups: int = Field(default=1, ge=1, le=2**53-1)
    attempts: int = Field(default=1, ge=1, le=100)
    action: Literal['OPEN', 'CLOSE']
    trade_date: str
    venue: str | None = None
    liquidity: Literal['ADD', 'REMOVE', 'UNKNOWN'] = 'UNKNOWN'
    penny: bool | None = None
    counterparty_class: CustomerClass | None = None
    underlying_kind: Literal['STOCK', 'ETF', 'UNKNOWN'] = 'UNKNOWN'
    order_kind: Literal['SIMPLE', 'COMPLEX', 'UNKNOWN'] = 'UNKNOWN'
    auction: Literal['NONE', 'OPEN', 'AUCTION', 'UNKNOWN'] = 'UNKNOWN'
    venue_routed: bool | None = None

    @model_validator(mode='after')
    def checked(self):
        validate_fee_contract_scope(self.legs)
        require(date.fromisoformat(self.trade_date).isoformat() == self.trade_date,
            'FEE_QUERY_INVALID', 'Trade date must be an ISO New York calendar date.')
        ids = [x.leg_id for x in self.legs]
        require(len(set(ids)) == len(ids) and len({x.contract.contract_id for x in self.legs}) == len(ids)
            and len(self.premiums) == len(ids) and {x.leg_id for x in self.premiums} == set(ids),
            'FEE_QUERY_INVALID', 'Each exact economic leg needs one independently specified premium.')
        require(self.venue is None or self.venue in ORF, 'FEE_QUERY_INVALID', 'Unknown execution venue.')
        return self


class IBKROptionFeeComponent(EvidenceModel):
    name: str
    leg_id: str | None = None
    cash: str | None
    formula: str
    source_refs: list[str]
    reason_codes: list[str] = Field(default_factory=list)
    minimum_cash: str | None = None
    maximum_cash: str | None = None
    range_basis: str | None = None


class IBKROptionFeeEstimate(EvidenceModel):
    schema_version: Literal['ibkr-us-options-estimate.v1'] = 'ibkr-us-options-estimate.v1'
    basis: Literal['ESTIMATE'] = 'ESTIMATE'
    config: IBKROptionFeeConfig
    query: IBKROptionFeeQuery
    complete: bool
    components: list[IBKROptionFeeComponent]
    known_subtotal_cash: str
    estimated_total_cash: str | None
    reason_codes: list[str]
    source_refs: list[str]
    catalog_hash: Hash
    config_hash: Hash
    query_hash: Hash
    evidence_hash: Hash
    execution_authority: Literal[False] = False
    guaranteed_upper_bound: Literal[False] = False

    @model_validator(mode='after')
    def checked(self):
        require(self.config_hash == digest(self.config.model_dump(mode='json'))
            and self.query_hash == digest(self.query.model_dump(mode='json'))
            and self.evidence_hash == digest(self.model_dump(mode='json', exclude={'evidence_hash'})),
            'FEE_EVIDENCE_CHANGED', 'Fee estimate contents changed.')
        require(self.complete == (self.estimated_total_cash is not None)
            and self.complete == all(x.cash is not None for x in self.components),
            'FEE_EVIDENCE_INVALID', 'An incomplete estimate cannot report an all-component total.')
        return self


def default_draft():
    """Editable draft only: no invented monthly volume, tax or account class."""
    return IBKROptionFeeConfig().model_dump(mode='json')


def catalog():
    value = dict(source_version=SOURCE_VERSION, observed_date='2026-11-14', currency='USD',
        scope='STANDARD_US_STOCK_ETF_AMERICAN_PHYSICAL_OPTIONS',
        commission_source=COMMISSION_SOURCE, orf_source=ORF_SOURCE,
        orf_effective_from='2026-11-01', orf_per_contract=dict(ORF),
        options=dict(plan=['PRO', 'LITE'], routing=['SMART', 'DIRECT'],
            customer_class=['PUBLIC_CUSTOMER', 'PROFESSIONAL_CUSTOMER', 'FIRM', 'BROKER_DEALER', 'MARKET_MAKER', 'UNKNOWN'],
            venues=[dict(value=v, label=v, orf_rate=r) for v, r in ORF.items()]),
        commission_minimum_per_order_per_leg='1', direct_per_contract='1',
        pro_tiers=[dict(through=10000, premium_below_005='0.25', premium_below_010='0.50', other='0.65'),
            dict(through=50000, premium_below_005='0.25', other='0.50'),
            dict(through=100000, all='0.25'), dict(through=None, all='0.15')],
        lite_first_1000_per_contract='0.65', occ_per_contract='0.025', cat_per_contract='0.0003',
        sec_sell_notional_rate='0.0000206',
        taf_holiday=dict(from_date='2026-10-01', through_date='2026-12-31', sell_contract_rate='0'),
        notes=['MONTHLY_VOLUME_US_AND_CANADA_COMBINED_MARGINAL', 'MINIMUM_EACH_COMBO_LEG',
            'MODIFIED_ORDERS_MAY_RESTART_MINIMUM', 'ATTEMPTS_REPEAT_INITIAL_VOLUME_TIER_NO_FUTURE_DISCOUNT',
            'ACTUAL_STATEMENT_FEES_REMAIN_SEPARATE',
            'FUTURE_SMART_VENUE_AND_PREMIUM_UNKNOWN', 'PUBLISHED_RATE_SNAPSHOT_SUBJECT_TO_CHANGE'],
        execution_authority=False)
    sources = json.loads(files(__package__).joinpath('ibkr_fee_sources.json').read_text())
    value['primary_sources'] = sources['primary_sources']
    value['source_retention_format'] = sources['retention_format']
    value['venue_schedules'] = sources['venues']
    from .ibkr_exchange_fees import exchange_rate
    examples = []
    for venue in ORF:
        cfg = SimpleNamespace(plan='PRO', routing='DIRECT', direct_venue=venue, customer_class='PUBLIC_CUSTOMER')
        q = SimpleNamespace(venue=None, order_kind='SIMPLE', auction='NONE', penny=True,
            liquidity='REMOVE', counterparty_class='PROFESSIONAL_CUSTOMER', underlying_kind='ETF', venue_routed=False)
        take, source, take_reasons = exchange_rate(cfg, q, 'QQQ', 1)
        q.liquidity = 'ADD'
        make, _, make_reasons = exchange_rate(cfg, q, 'QQQ', 1)
        examples.append(dict(venue=venue, symbol='QQQ', customer_class='PUBLIC_CUSTOMER', penny=True,
            order_kind='SIMPLE', auction='NONE', counterparty_class='PROFESSIONAL_CUSTOMER', venue_routed=False,
            remove_per_contract=None if take is None else S(take),
            add_per_contract=None if make is None else S(make),
            reason_codes=sorted(set(take_reasons+make_reasons)), source=source,
            basis='EXPLICIT_CONDITION_EXAMPLE_NOT_ACCOUNT_FACT'))
    value['exchange_condition_examples'] = examples
    value['smart_estimate'] = dict(orf_per_contract_min='0', orf_per_contract_max='0.024',
        orf_basis='Nov1 published venue alternatives, not a universal all-in fee bound',
        exchange_total=None, all_in_total=None,
        reason_codes=['SMART_EXECUTION_VENUE_UNKNOWN', 'LIQUIDITY_AND_COUNTERPARTY_MAY_BE_UNKNOWN',
            'TAX_AND_INTRODUCER_ARE_ACCOUNT_SPECIFIC', 'COMPONENT_RANGES_ARE_NOT_FUTURE_GUARANTEES'])
    # Freeze the unchanged published financial rule directory before adding
    # UI/default metadata. This equals the original e5f8075 catalog hash, so
    # explicitly saved PRO/LITE estimates keep their exact historical replay.
    value['pricing_hash'] = digest(value)
    value['options']['plan'] = ['UNKNOWN', *value['options']['plan']]
    value['content_hash'] = digest(value)
    return value


def _commission(config, premium, quantity, before):
    require(config.plan in {'PRO', 'LITE'}, 'PRICING_PLAN_UNKNOWN',
        'The actual IBKR pricing plan is unknown; do not infer Pro or Lite.')
    if config.routing == 'DIRECT':
        return max(Decimal('1'), Decimal(quantity))
    total, remaining, count = Decimal(0), quantity, before
    # A single order can straddle volume tiers; apply marginal rates.
    while remaining:
        if config.plan == 'LITE' and count < 1000:
            end, rate = 1000, Decimal('0.65')
        elif count < 10000:
            end = 10000
            rate = Decimal('0.25') if premium < Decimal('0.05') else (Decimal('0.50') if premium < Decimal('0.10') else Decimal('0.65'))
        elif count < 50000:
            end, rate = 50000, Decimal('0.25') if premium < Decimal('0.05') else Decimal('0.50')
        elif count < 100000:
            end, rate = 100000, Decimal('0.25')
        else:
            end, rate = count + remaining, Decimal('0.15')
        size = min(remaining, end - count)
        total += size * rate
        count, remaining = count + size, remaining - size
    return max(Decimal('1'), total)


def config_hash(config):
    config = IBKROptionFeeConfig.model_validate(config)
    return digest(config.model_dump(mode='json'))


def _cash(value):
    # Estimate precision only, never round or replace native fee facts.
    return S(value.quantize(Decimal('0.000000000001'), rounding=ROUND_CEILING))


def _exchange(config, query, symbol, quantity):
    from .ibkr_exchange_fees import exchange_rate
    return exchange_rate(config, query, symbol, quantity)


def estimate(config, query):
    config = IBKROptionFeeConfig.model_validate(config)
    query = IBKROptionFeeQuery.model_validate(query)
    require(config.source_version == SOURCE_VERSION, 'FEE_SOURCE_VERSION_UNSUPPORTED',
        'The configured fee source snapshot is not installed; preserve it and select the actual current catalog.')
    require(config.routing != 'DIRECT' or query.venue is None or config.direct_venue in {None, query.venue},
        'FEE_QUERY_INVALID', 'The estimate venue differs from the configured direct route.')
    if query.order_kind == 'SIMPLE':
        require(len(query.legs) == 1, 'FEE_QUERY_INVALID', 'A simple option order has exactly one economic leg.')
    components = []
    def add(name, cash, formula, sources, leg_id=None, reasons=(), minimum=None, maximum=None):
        components.append(IBKROptionFeeComponent(name=name, leg_id=leg_id,
            cash=None if cash is None else _cash(cash), formula=formula,
            source_refs=list(sources), reason_codes=list(reasons),
            minimum_cash=None if minimum is None else _cash(minimum),
            maximum_cash=None if maximum is None else _cash(maximum),
            range_basis='PUBLISHED_COMPONENT_ALTERNATIVES_NOT_ALL_IN_BOUND' if minimum is not None else None))
    prices = {p.leg_id: D(p.premium) for p in query.premiums}
    count = config.monthly_contracts
    venue = query.venue or config.direct_venue
    with localcontext() as ctx:
        ctx.prec = 160
        for leg in query.legs:
            quantity = query.groups * abs(leg.ratio)
            total_quantity = quantity * query.attempts
            premium = prices[leg.leg_id]
            buy = leg.ratio > 0 if query.action == 'OPEN' else leg.ratio < 0
            side = 'BUY' if buy else 'SELL'
            commission = (_commission(config, premium, quantity, count or 0) * query.attempts
                if config.plan != 'UNKNOWN' and (config.routing == 'DIRECT' or count is not None) else None)
            commission_reasons = (['PRICING_PLAN_UNKNOWN'] if config.plan == 'UNKNOWN' else [])
            if commission is None and count is None:
                commission_reasons.append('MONTHLY_CONTRACT_VOLUME_UNKNOWN')
            add('COMMISSION', commission, 'max(USD1 per leg, marginal commission for the initial attempt) * attempts; no future-volume discount credited',
                [COMMISSION_SOURCE], leg.leg_id, commission_reasons)
            if count is not None:
                count += quantity
            add('OCC', Decimal('0.025') * total_quantity, 'USD0.025 * contracts * attempts', [COMMISSION_SOURCE], leg.leg_id)
            add('CAT', Decimal('0.0003') * total_quantity, 'USD0.0003 * contracts * attempts', [COMMISSION_SOURCE], leg.leg_id)
            add('SEC', Decimal('0') if buy else Decimal('0.0000206') * premium * leg.contract.multiplier * total_quantity,
                'SELL only:0.0000206 * specified premium * multiplier * contracts * attempts', [COMMISSION_SOURCE], leg.leg_id)
            holiday = '2026-10-01' <= query.trade_date <= '2026-12-31'
            add('TAF', Decimal('0') if buy or holiday else None,
                'SELL-contract fee holiday2026-10-01..2026-12-31; outside this period unknown', [COMMISSION_SOURCE], leg.leg_id,
                [] if buy or holiday else ['TAF_RATE_OUTSIDE_VERIFIED_HOLIDAY'])
            orf = None
            if query.trade_date >= '2026-11-01' and config.customer_class != 'UNKNOWN':
                if config.customer_class not in {'PUBLIC_CUSTOMER', 'PROFESSIONAL_CUSTOMER'}:
                    orf = Decimal('0')
                elif venue in ORF:
                    orf = D(ORF[venue]) * total_quantity
            add('ORF', orf, 'OCC customer classification, actual/declared venue Nov1 schedule * contracts * attempts',
                [ORF_SOURCE, COMMISSION_SOURCE], leg.leg_id, [] if orf is not None else ['ORF_VENUE_OR_CLASS_OR_DATE_UNKNOWN'],
                minimum=Decimal('0') if orf is None and query.trade_date >= '2026-11-01' else None,
                maximum=Decimal('0.024') * total_quantity if orf is None and query.trade_date >= '2026-11-01' else None)
            rate, source, reasons = _exchange(config, query, leg.contract.underlying, quantity)
            add('EXCHANGE', None if rate is None else rate * total_quantity,
                'Exact official participant/venue/liquidity/order conditions * contracts * attempts', [source], leg.leg_id, reasons)
        contracts = query.groups * sum(abs(x.ratio) for x in query.legs)
        intro = (None if config.introducer_per_contract is None or config.introducer_per_order is None else
            (D(config.introducer_per_contract) * contracts + D(config.introducer_per_order)) * query.attempts)
        add('INTRODUCER', intro, '(declared profile per-contract * contracts + per-order) * attempts',
            ['DECLARED_IB_PROFILE_CONFIGURATION'], reasons=[] if intro is not None else ['INTRODUCER_CHARGE_UNKNOWN'])
        base_known = all(x.cash is not None for x in components)
        base = sum((D(x.cash) for x in components if x.cash is not None), Decimal(0))
        tax = (max(Decimal('0'), base) * D(config.tax_rate)
            if config.tax_rate is not None and base_known else None)
        # Explicit no-tax profile knowledge does not depend on an unknown base.
        if config.tax_rate == '0':
            tax = Decimal('0')
        add('TAX', tax, 'declared profile tax fraction * positive modeled charges; tax applicability is a profile assumption',
            [COMMISSION_SOURCE, 'DECLARED_IB_PROFILE_CONFIGURATION'], reasons=[] if tax is not None else ['TAX_RATE_OR_TAXABLE_BASE_UNKNOWN'])
        known = sum((D(x.cash) for x in components if x.cash is not None), Decimal(0))
        complete = all(x.cash is not None for x in components)
        reasons = sorted({r for x in components for r in x.reason_codes})
        source_refs = sorted({s for x in components for s in x.source_refs})
        wire = dict(schema_version='ibkr-us-options-estimate.v1', basis='ESTIMATE',
            config=config.model_dump(mode='json'), query=query.model_dump(mode='json'), complete=complete,
            components=[x.model_dump(mode='json') for x in components], known_subtotal_cash=_cash(known),
            estimated_total_cash=S(known.quantize(Decimal('0.01'), rounding=ROUND_CEILING)) if complete else None,
            reason_codes=reasons + ['CONDITIONAL_ESTIMATE_NOT_ACTUAL_FEE', 'NOT_A_GUARANTEED_UPPER_BOUND',
                'ATTEMPTS_ASSUME_EACH_FULL_ORDER', 'ATTEMPTS_REPEAT_INITIAL_VOLUME_TIER_NO_FUTURE_DISCOUNT',
                'DECLARED_PREMIUM_NOT_FUTURE_SELL_CEILING',
                'PROFILE_TAX_BASE_ASSUMPTION', 'PUBLISHED_RATE_SNAPSHOT_SUBJECT_TO_CHANGE'],
            source_refs=source_refs, catalog_hash=catalog()['pricing_hash'],
            config_hash=config_hash(config), query_hash=digest(query.model_dump(mode='json')),
            execution_authority=False, guaranteed_upper_bound=False)
        return IBKROptionFeeEstimate(evidence_hash=digest(wire), **wire)


def replay(value):
    evidence = IBKROptionFeeEstimate.model_validate(value)
    expected = estimate(evidence.config, evidence.query)
    require(expected == evidence, 'FEE_EVIDENCE_CHANGED', 'The installed official fee model does not replay this estimate.')
    return expected


class IBKROptionFeeProfileSource(EvidenceModel):
    schema_version: Literal['ibkr-current-profile-fees.v1'] = 'ibkr-current-profile-fees.v1'
    context: ExecutionTarget
    profile_id: str = Field(min_length=1, max_length=128)
    profile_revision: int = Field(ge=1)
    connection_revision: int = Field(ge=1)
    config: IBKROptionFeeConfig
    config_hash: Hash

    @model_validator(mode='after')
    def checked(self):
        require(self.context.broker == 'IBKR' and self.profile_id == self.context.profile_id
            and self.config_hash == config_hash(self.config), 'FEE_PROFILE_SOURCE_INVALID',
            'Fee source must retain the actual current IBKR profile and exact config hash.')
        return self


class IBKROptionFeeSourceResponse(EvidenceModel):
    configured: bool
    profile_id: str = Field(min_length=1, max_length=128)
    profile_revision: int = Field(ge=1)
    connection_revision: int = Field(ge=1)
    config: IBKROptionFeeConfig | None
    config_hash: Hash | None
    profile_source: IBKROptionFeeProfileSource | None
    default_draft: IBKROptionFeeConfig | None = None
    catalog: dict | None = None

    @model_validator(mode='after')
    def checked(self):
        require(self.configured == all(x is not None for x in (self.config, self.config_hash, self.profile_source))
            and (self.configured or all(x is None for x in (self.config, self.config_hash, self.profile_source))),
            'FEE_PROFILE_SOURCE_INVALID', 'Unconfigured is an explicit normal state; partially configured sources are invalid.')
        if self.profile_source is not None:
            source = self.profile_source
            require((source.profile_id, source.profile_revision, source.connection_revision, source.config, source.config_hash)
                == (self.profile_id, self.profile_revision, self.connection_revision, self.config, self.config_hash),
                'FEE_PROFILE_SOURCE_INVALID', 'Current profile wrapper changed its original config or revisions.')
        if self.catalog is not None:
            require(self.catalog == catalog(), 'FEE_PROFILE_SOURCE_INVALID', 'The server fee catalog differs from the installed SDK snapshot.')
        return self


class IBKROptionFeeEstimateResponse(EvidenceModel):
    profile_source: IBKROptionFeeProfileSource
    estimate: IBKROptionFeeEstimate

    @model_validator(mode='after')
    def checked(self):
        require(self.profile_source.config == self.estimate.config
            and self.profile_source.config_hash == self.estimate.config_hash,
            'FEE_PROFILE_SOURCE_INVALID', 'Fee estimate must preserve its independently read configured source.')
        replay(self.estimate)
        return self
