"""Small, deterministic option-analysis providers. No execution authority.

The GEX provider measures *unsigned* long-option gamma and OI shape in an
explicitly bounded chain. Neither OI nor these measurements identify dealers.
Rules are research hypotheses, not calibrated return or direction forecasts.
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from .account_evidence import EvidenceModel, Hash
from .canonical import decimal_string as S, decimal_value as D, digest, utc_datetime, utc_string
from .errors import require


class ChainLeg(EvidenceModel):
    contract_id: str
    expiry: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    right: str = Field(pattern='^[CP]$')
    strike: str
    multiplier: int = Field(gt=0)
    bid: str | None
    ask: str | None
    quote_at: str | None
    gamma: str | None
    iv_decimal: str | None
    greeks_at: str | None
    open_interest: int | None = Field(default=None, ge=0)
    oi_date: str | None
    oi_observed_at: str | None = None

    @model_serializer(mode='wrap')
    def preserve_legacy_observations(self, handler):
        wire = handler(self)
        if self.oi_observed_at is None:wire.pop('oi_observed_at', None)
        return wire

    @model_validator(mode='after')
    def values(self):
        require(D(self.strike)>0, 'CHAIN_INPUT_INVALID', 'Strikes must be positive.')
        date.fromisoformat(self.expiry)
        if self.oi_date is not None:date.fromisoformat(self.oi_date)
        for name in ('bid','ask','gamma','iv_decimal'):
            value=getattr(self,name)
            require(value is None or D(value)>=0, 'CHAIN_INPUT_INVALID', 'Chain prices and long-option gamma/IV must be nonnegative.')
        for name in ('quote_at','greeks_at','oi_observed_at'):
            if getattr(self,name) is not None: utc_datetime(getattr(self,name))
        return self


class MarketChainContext(EvidenceModel):
    snapshot_id: str
    source_hash: Hash
    underlying: str
    as_of: str
    spot: str | None
    spot_at: str | None
    source: str
    complete: bool
    reference_only: bool = False
    legs: list[ChainLeg] = Field(max_length=2500)

    @model_validator(mode='after')
    def identity(self):
        utc_datetime(self.as_of)
        if self.spot_at is not None: utc_datetime(self.spot_at)
        require(self.spot is None or D(self.spot)>0, 'CHAIN_INPUT_INVALID', 'Spot must be positive.')
        require(len({leg.contract_id for leg in self.legs})==len(self.legs), 'CHAIN_INPUT_INVALID', 'Duplicate chain contracts.')
        self.legs.sort(key=lambda leg:(leg.expiry,D(leg.strike),leg.right,leg.contract_id))
        return self


RULES = dict(version='2.4.0', near_spot_radius_usd='3', concentration_threshold='0.65',
    quote_max_age_seconds=900, oi_max_age_calendar_days=7,
    reference_max_age_calendar_days=7,
    convention='UNSIGNED_LONG_OPTION_GAMMA_OI', status='EXPERIMENTAL_RESEARCH_RULES')
RULE_HASH = digest(RULES)


def measurement(value):
    # Derived descriptive measurements use the domain's 12-decimal wire scale.
    return S(value.quantize(Decimal('0.000000000001')))
LIMITATIONS = ['公开 OI 不说明持仓方或买卖方向；无符号 Gamma 代理不代表 dealer 净持仓。',
    '只描述所查询期权链的结构，不预测方向、停留概率、胜率或收益；仍待研究验证。']


def providers(scenario):
    require(scenario in {'STUDIO','OPTIONS_TRADING'},'ALGORITHM_SCENARIO_INVALID','Unknown option scenario.')
    items=[dict(provider_id='gex_rules',display_name='GEX',provider_version=RULES['version'],
        content_hash=RULE_HASH if scenario=='STUDIO' else price_provider_content_hash(),schema_version='option.algorithm-result/v1',execution_mode='DETERMINISTIC',
        capabilities=['analysis','template_recommendation'] if scenario=='STUDIO' else ['analysis','plan_pricing'],
        scenario=scenario,llm_required=False,execution_authority=False)]
    if scenario == 'OPTIONS_TRADING':
        from .expectancy import VERSION
        terms = dict(provider_id='expectancy_rules', display_name='EV', provider_version=VERSION,
            schema_version='option.expectancy-result/v1', execution_mode='DETERMINISTIC',
            capabilities=['template_recommendation', 'candidate_evaluation'], scenario=scenario,
            llm_required=False, execution_authority=False)
        items.append(dict(**terms, content_hash=digest(terms)))
    return dict(items=items, execution_authority=False)


def price_provider_content_hash():
    from .gex_pricing import PRICING_HASH
    return digest(dict(chain_rule_content_hash=RULE_HASH,pricing_rule_content_hash=PRICING_HASH))


def analyze_chain(context, catalog):
    """Only frozen market context and versioned catalog enter this result hash."""
    context=MarketChainContext.model_validate(context)
    wire=context.model_dump(mode='json')
    asof=utc_datetime(context.as_of)
    missing=set()
    if not context.complete or not context.legs: missing.add('CHAIN_SNAPSHOT_INCOMPLETE')
    if context.spot is None or context.spot_at is None: missing.add('UNDERLYING_REFERENCE_UNAVAILABLE')
    clocks=[asof]
    if context.spot_at:
        clocks.append(utc_datetime(context.spot_at))
    for leg in context.legs:
        if leg.gamma is None or leg.iv_decimal is None or leg.greeks_at is None: missing.add('GREEKS_MISSING')
        if leg.open_interest is None or (leg.oi_date is None and leg.oi_observed_at is None): missing.add('OI_MISSING')
        if leg.bid is None or leg.ask is None or leg.quote_at is None: missing.add('QUOTE_MISSING')
        elif not 0<=D(leg.bid)<=D(leg.ask) or D(leg.ask)<=0: missing.add('QUOTE_INVALID')
        if leg.quote_at: clocks.append(utc_datetime(leg.quote_at))
        if leg.greeks_at: clocks.append(utc_datetime(leg.greeks_at))
        if leg.oi_observed_at:
            oi_clock=utc_datetime(leg.oi_observed_at)
            if oi_clock>asof or (asof-oi_clock).total_seconds()>RULES['oi_max_age_calendar_days']*86400:
                missing.add('OI_DATE_UNSUPPORTED')
        if leg.oi_date and (date.fromisoformat(leg.oi_date)>asof.date() or (asof.date()-date.fromisoformat(leg.oi_date)).days>RULES['oi_max_age_calendar_days']): missing.add('OI_DATE_UNSUPPORTED')
        if date.fromisoformat(leg.expiry)<asof.date(): missing.add('CONTRACT_EXPIRED')
    if any(clock>asof for clock in clocks): missing.add('MARKET_SOURCE_TIME_INVALID')
    if context.reference_only:
        if any((asof-clock).total_seconds()>RULES['reference_max_age_calendar_days']*86400 for clock in clocks):missing.add('MARKET_REFERENCE_TOO_OLD')
        # Last-known option references never become new option quotes. The
        # live underlying and actual capture clock bound this research result.
        expiry_clocks=[asof,*([utc_datetime(context.spot_at)] if context.spot_at else [])]
    else:
        if any((asof-clock).total_seconds()>RULES['quote_max_age_seconds'] for clock in clocks): missing.add('MARKET_SOURCE_STALE')
        expiry_clocks=clocks
    expires=utc_string(min(expiry_clocks)+timedelta(seconds=RULES['quote_max_age_seconds']))
    features=dict(regime=None,gross_gamma_proxy=None,signed_dealer_gamma=None,near_spot_oi_fraction=None,
        oi_peak_strike=None,oi_low_strike=None,oi_high_strike=None,oi_weighted_iv=None,
        actual_dealer_positions_known=False,directional_certainty=False)
    desired=[]
    if not missing:
        total=sum(leg.open_interest for leg in context.legs)
        if total<=0: missing.add('OI_DISTRIBUTION_EMPTY')
        else:
            spot=D(context.spot)
            near=sum(leg.open_interest for leg in context.legs if abs(D(leg.strike)-spot)<=D(RULES['near_spot_radius_usd']))
            oi={}
            for leg in context.legs: oi[D(leg.strike)]=oi.get(D(leg.strike),0)+leg.open_interest
            fraction=Decimal(near)/total
            peak=min(oi,key=lambda strike:(-oi[strike],abs(strike-spot),strike))
            def quantile(fraction):
                cumulative=0
                for strike in sorted(oi):
                    cumulative+=oi[strike]
                    if cumulative>=Decimal(total)*fraction:return S(strike)
                return S(max(oi))
            features.update(regime='center_concentrated' if fraction>=D(RULES['concentration_threshold']) else 'distributed',
                gross_gamma_proxy=measurement(sum(D(leg.gamma)*leg.open_interest*leg.multiplier*spot**2*D('0.01') for leg in context.legs)),
                near_spot_oi_fraction=measurement(fraction),oi_peak_strike=S(peak),oi_low_strike=quantile(D('0.1')),oi_high_strike=quantile(D('0.9')),
                oi_weighted_iv=measurement(sum(D(leg.iv_decimal)*leg.open_interest for leg in context.legs)/total))
            desired=['S09','S10','S11'] if features['regime']=='center_concentrated' else ['S12','S13']
    descriptions={
        'S09':(['双侧链支持比较有限风险四腿结构。','现价附近 OI 集中，可研究两侧保护的区间收益形状。'],'集中区不保证价格留在区间；需验证突破情景及成本。'),
        'S10':(['中心 OI 集中，支持铁蝶与宽翼结构对照。','双侧报价可用于比较中心敏感性和保护腿。'],'OI 峰值不是价格锚，不代表停留概率。'),
        'S11':(['集中区可提供蝶式中心行权价的研究参照。','完整侧翼报价支持有限净支出的结构比较。'],'到期位于中心只是待检验情景。'),
        'S12':(['OI 分布分散，可研究跨式的双向波动敞口。','同到期 Call/Put 报价支持比较双侧权利金成本。'],'分散 OI 不预测波动扩大；需检验时间损耗和盈亏平衡点。'),
        'S13':(['分散链可研究宽跨式与跨式的成本差别。','两侧行权价提供不同翼宽的研究对照。'],'不能由 OI 推断突破概率；需验证双侧成本和尾部情景。')}
    recommendations=[];evaluated=[]
    for item in sorted(catalog,key=lambda item:item['template_id']):
        identity=item['template_id'];reason=None
        if missing:reason='MARKET_INPUT_MISSING'
        elif identity not in desired:reason='LOWER_CHAIN_STRUCTURE_RANK'
        elif not item.get('available'):reason='TEMPLATE_UNAVAILABLE'
        else:
            # Do not advertise a structure the bounded chain cannot construct.
            expiries={leg.expiry for leg in context.legs}
            usable=False
            for expiry in expiries:
                calls={D(leg.strike) for leg in context.legs if leg.expiry==expiry and leg.right=='C'}
                puts={D(leg.strike) for leg in context.legs if leg.expiry==expiry and leg.right=='P'}
                if identity=='S11':usable|=any(a<b and 2*b-a in calls for a in calls for b in calls)
                elif identity=='S12':usable|=bool(calls&puts)
                elif identity=='S13':usable|=bool(calls and puts and min(puts)<max(calls))
                elif identity=='S10':usable|=any(any(a<center for a in puts) and any(b>center for b in calls) for center in calls&puts)
                else:usable|=len(puts)>=2 and len(calls)>=2 and sorted(puts)[1]<sorted(calls)[-2]
            if not usable:reason='STRUCTURE_COVERAGE_INSUFFICIENT'
        evaluated.append(dict(template_id=identity,reason_code=reason,pin=item.get('pin')))
        if reason is None:
            reasons,limit=descriptions[identity]
            recommendations.append(dict(recommendation_id='gex-'+identity,template_id=identity,name=item['name'],
                rank=desired.index(identity)+1,status='VALID_FOR_RESEARCH',reasons=reasons,limitations=[limit],
                pin=item.get('pin'),research_validation='UNVALIDATED',execution_authority=False))
    recommendations.sort(key=lambda item:item['rank'])
    body=dict(schema_version='option.algorithm-result/v1',provider_id='gex_rules',provider_version=RULES['version'],
        provider_content_hash=RULE_HASH,rule_configuration=RULES,normalized_context=wire,
        context_hash=digest(dict(market=wire,rules=RULE_HASH,catalog=catalog)),template_catalog_revision=digest(catalog),
        generated_at=context.as_of,expires_at=expires,availability='UNAVAILABLE' if missing else 'AVAILABLE',
        reason_codes=sorted(missing),derived_features=features,recommendations=recommendations,catalog_evaluation=evaluated,
        limitations=LIMITATIONS+(['OI 使用供应商实际接收时刻；业务日期未报告，不宣称该值属于当日持仓。']
            if any(leg.oi_date is None and leg.oi_observed_at is not None for leg in context.legs) else [])
            +(['链包含最近观测的期权参考；原始报价及 Greeks 时点保留，不代表新的可执行期权行情。'] if context.reference_only else []),execution_authority=False)
    body['snapshot_hash']=digest(body)
    body['result_id']='gex-'+body['snapshot_hash'][:40]
    return body


def current_validity(result, now):
    if result['availability']!='AVAILABLE':return 'INVALID'
    if utc_datetime(now)>=utc_datetime(result['expires_at']):return 'EXPIRED'
    return 'VALID'


def adoption_scope(result, underlying, min_dte, max_dte, now):
    from zoneinfo import ZoneInfo
    today=utc_datetime(now).astimezone(ZoneInfo('America/New_York')).date()
    dates=sorted({leg['expiry'] for leg in result['normalized_context']['legs']
        if min_dte<=(date.fromisoformat(leg['expiry'])-today).days<=max_dte})
    reasons=[]
    if result['normalized_context']['underlying']!=underlying: reasons.append('UNDERLYING_SCOPE_MISMATCH')
    if not dates:reasons.append('EXPIRY_COVERAGE_MISMATCH')
    return dict(available=not reasons,reason_codes=reasons,expiries=dates)


class AlgorithmProviderManifest(EvidenceModel):
    provider_id: str
    display_name: str
    provider_version: str
    content_hash: Hash
    schema_version: str
    execution_mode: Literal['DETERMINISTIC']
    capabilities: list[str]
    scenario: Literal['STUDIO','OPTIONS_TRADING']
    llm_required: Literal[False]
    execution_authority: Literal[False]


class AlgorithmProviderListing(EvidenceModel):
    items: list[AlgorithmProviderManifest]
    execution_authority: Literal[False]


class GexRuleConfiguration(EvidenceModel):
    version: str
    near_spot_radius_usd: str
    concentration_threshold: str
    quote_max_age_seconds: int
    oi_max_age_calendar_days: int
    reference_max_age_calendar_days: int
    convention: str
    status: str


class GexFeatures(EvidenceModel):
    regime: str | None
    gross_gamma_proxy: str | None
    signed_dealer_gamma: None
    near_spot_oi_fraction: str | None
    oi_peak_strike: str | None
    oi_low_strike: str | None
    oi_high_strike: str | None
    oi_weighted_iv: str | None
    actual_dealer_positions_known: Literal[False]
    directional_certainty: Literal[False]


class AlgorithmTemplatePin(EvidenceModel):
    template_id: str | None
    version_id: str | None
    version: int
    content_hash: str | None


class AlgorithmTemplateRecommendation(EvidenceModel):
    recommendation_id: str
    template_id: str
    name: str
    rank: int
    status: str
    reasons: list[str]
    limitations: list[str]
    pin: AlgorithmTemplatePin | None
    research_validation: Literal['UNVALIDATED']
    execution_authority: Literal[False]


class AlgorithmTemplateEvaluation(EvidenceModel):
    template_id: str
    reason_code: str | None
    pin: AlgorithmTemplatePin | None


class AlgorithmResultEvidence(EvidenceModel):
    schema_version: str
    provider_id: str
    provider_version: str
    provider_content_hash: Hash
    rule_configuration: GexRuleConfiguration
    normalized_context: MarketChainContext
    context_hash: Hash
    template_catalog_revision: Hash
    generated_at: str
    expires_at: str
    availability: Literal['AVAILABLE','UNAVAILABLE']
    reason_codes: list[str]
    derived_features: GexFeatures
    recommendations: list[AlgorithmTemplateRecommendation]
    catalog_evaluation: list[AlgorithmTemplateEvaluation]
    limitations: list[str]
    execution_authority: Literal[False]
    snapshot_hash: Hash
    result_id: str


class AlgorithmResultEnvelope(EvidenceModel):
    result: AlgorithmResultEvidence
    current_validity: Literal['VALID','INVALID','EXPIRED']


class AlgorithmAdoptionEvidence(EvidenceModel):
    source: Literal['gex_rules']
    result_id: str
    snapshot_hash: Hash
    recommendation_id: str
    profile_id: str
    template_pin: AlgorithmTemplatePin
    provider_version: str
    provider_content_hash: Hash
    chain_snapshot_id: str
    chain_source_hash: Hash
    covered_expiries: list[str]
    execution_authority: Literal[False]
