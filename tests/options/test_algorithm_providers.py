from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace as N

import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.options.algorithm_providers import (
    MarketChainContext, analyze_chain, adoption_scope, current_validity, AlgorithmResultEvidence, providers,
)
from ati_shared_sdk.common.options.gex_pricing import allocate_references, price_groups
from ati_shared_sdk.common.options.errors import OptionDomainError


def chain(distributed=False):
    legs=[]
    for strike in range(94,107):
        for right in ('C','P'):
            oi=1000 if (abs(strike-100)>3 if distributed else strike==100) else 5
            legs.append(dict(contract_id=f'{strike}{right}',expiry='2026-11-20',right=right,strike=str(strike),multiplier=100,
                bid='2',ask='2.1',quote_at='2026-10-28T14:00:00Z',gamma='0.02',iv_decimal='0.2',
                greeks_at='2026-10-28T14:00:00Z',open_interest=oi,oi_date='2026-10-27'))
    return dict(snapshot_id='chain-b' if distributed else 'chain-a',source_hash=('b' if distributed else 'a')*64,
        underlying='QQQ',as_of='2026-10-28T14:00:00Z',spot='100',spot_at='2026-10-28T14:00:00Z',
        source='SYNTHETIC_TEST_ONLY',complete=True,legs=legs)


def catalog():
    return [dict(template_id=identity,name=identity,available=True,pin=dict(template_id='t-'+identity,version_id='v-'+identity,version=1,content_hash='a'*64))
        for identity in ('S04','S09','S10','S11','S12','S13')]


def test_chain_drives_actual_three_or_two_distinct_research_templates():
    for distributed,expected in [(False,['S09','S10','S11']),(True,['S12','S13'])]:
        result=analyze_chain(chain(distributed),catalog())
        assert [r['template_id'] for r in result['recommendations']]==expected
        assert all(len(r['reasons'])>=2 and r['limitations'] and r['research_validation']=='UNVALIDATED' for r in result['recommendations'])
        assert result['derived_features']['signed_dealer_gamma'] is None
        assert result['derived_features']['directional_certainty'] is False
        assert AlgorithmResultEvidence.model_validate(result).result_id==result['result_id']


def test_reordered_chain_same_hash_and_reread_does_not_extend_original_ttl():
    context=chain();a=analyze_chain(context,catalog())
    context['legs'].reverse();b=analyze_chain(context,catalog())
    assert a==b
    assert current_validity(a,'2026-10-28T14:01:00Z')=='VALID'
    assert current_validity(a,a['expires_at'])=='EXPIRED'
    assert analyze_chain(context,catalog())==a


@pytest.mark.parametrize('field,value,reason', [('gamma',None,'GREEKS_MISSING'),('open_interest',None,'OI_MISSING'),
    ('oi_date',None,'OI_MISSING'),('quote_at',None,'QUOTE_MISSING'),('ask','1','QUOTE_INVALID')])
def test_missing_values_remain_missing_without_zero_or_view_fallback(field,value,reason):
    context=chain();context['legs'][0][field]=value
    result=analyze_chain(context,catalog())
    assert result['recommendations']==[] and reason in result['reason_codes']
    assert result['normalized_context']['legs'][0][field]==value
    assert result['derived_features']['gross_gamma_proxy'] is None


def test_undated_native_oi_retains_its_actual_observation_without_inventing_business_date():
    context=chain()
    for leg in context['legs']:
        leg.update(oi_date=None,oi_observed_at=context['as_of'])
    result=analyze_chain(context,catalog())
    assert result['availability']=='AVAILABLE' and result['recommendations']
    assert all(leg['oi_date'] is None and leg['oi_observed_at']==context['as_of']
               for leg in result['normalized_context']['legs'])
    assert any('业务日期未报告' in text for text in result['limitations'])
    assert AlgorithmResultEvidence.model_validate(result).result_id==result['result_id']


@pytest.mark.parametrize('at',['2026-10-20T14:00:00Z','2026-10-28T14:00:01Z'])
def test_undated_oi_observation_still_rejects_stale_and_future_clocks(at):
    context=chain();context['legs'][0].update(oi_date=None,oi_observed_at=at)
    result=analyze_chain(context,catalog())
    assert result['availability']=='UNAVAILABLE' and 'OI_DATE_UNSUPPORTED' in result['reason_codes']


@pytest.mark.parametrize('field',['independent_view','user_regime','selected_template_id','dte','page'])
def test_research_view_and_ui_state_cannot_enter_market_context(field):
    context=chain();context[field]='bullish'
    with pytest.raises(ValidationError):MarketChainContext.model_validate(context)


def test_actual_zero_and_bounded_structure_coverage_are_honest():
    context=chain()
    for leg in context['legs']:leg['gamma']='0'
    result=analyze_chain(context,catalog());assert result['availability']=='AVAILABLE'
    assert Decimal(result['derived_features']['gross_gamma_proxy'])==0
    context['legs']=[leg for leg in context['legs'] if leg['right']=='C']
    result=analyze_chain(context,catalog())
    assert [r['template_id'] for r in result['recommendations']]==['S11']
    assert any(e['reason_code']=='STRUCTURE_COVERAGE_INSUFFICIENT' for e in result['catalog_evaluation'])


def test_catalog_pin_change_creates_new_evidence_without_rewriting_old_result():
    a=analyze_chain(chain(),catalog());changed=catalog();changed[1]['pin']['content_hash']='b'*64
    b=analyze_chain(chain(),changed)
    assert a['result_id']!=b['result_id'] and a['snapshot_hash']!=b['snapshot_hash']
    assert a['recommendations'][0]['pin']['content_hash']=='a'*64


def test_adoption_scope_is_separate_and_uses_real_expiry_intersection():
    result=analyze_chain(chain(),catalog());before=deepcopy(result)
    assert adoption_scope(result,'QQQ',20,30,'2026-10-28T14:00:00Z')['available']
    assert not adoption_scope(result,'SPY',20,30,'2026-10-28T14:00:00Z')['available']
    assert not adoption_scope(result,'QQQ',0,5,'2026-10-28T14:00:00Z')['available']
    assert result==before


def test_allocation_preserves_long_short_directions_and_exact_net_threshold():
    legs=[N(leg_id='long',ratio=2),N(leg_id='short',ratio=-3)]
    entries={'long':'3','short':'1'}
    for target in ('1.2','5.1','8','-7'):
        prices={r['leg_id']:Decimal(r['price']) for r in allocate_references(legs,entries,target)}
        assert abs(sum(leg.ratio*prices[leg.leg_id] for leg in legs)-Decimal(target))<Decimal('.00000000001')
        for leg in legs:
            assert prices[leg.leg_id]>0
            assert (prices[leg.leg_id]-Decimal(entries[leg.leg_id]))*leg.ratio*(Decimal(target)-3)>0


def test_native_model_prices_and_allocation_are_separate_evidence():
    from test_model_pricing import original_legs,inputs_for
    legs=original_legs();inputs=inputs_for(legs)
    result=analyze_chain(chain(),catalog())
    result['derived_features'].update(oi_low_strike='590',oi_peak_strike='600',oi_high_strike='610')
    result['normalized_context']['spot']='600'
    advice=price_groups(result,legs,[N(leg_id=leg.leg_id,min_tick='0.01') for leg in legs],inputs,
        {legs[0].leg_id:'4',legs[1].leg_id:'2'},horizon_minutes=60)
    assert not advice['execution_authority'] and len(advice['scenarios'])==3
    assert advice['field_groups'][-1]['available'] is False
    for group in advice['field_groups']:
        if not group['available']:continue
        prices={p['leg_id']:Decimal(p['price']) for p in group['leg_prices']}
        assert sum(leg.ratio*prices[leg.leg_id] for leg in legs)==Decimal(group['signed_net_value'])
    with pytest.raises(OptionDomainError,match='VIEW_TARGET_OUTSIDE_CONTRACT'):
        price_groups(result,legs,[N(leg_id=leg.leg_id,min_tick='0.01') for leg in legs],inputs,
            {legs[0].leg_id:'4',legs[1].leg_id:'2'},horizon_minutes=999999)
