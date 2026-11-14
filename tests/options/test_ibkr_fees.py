"""Official component arithmetic; incomplete conditions never become zero fees."""
from copy import deepcopy
from decimal import Decimal

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.ibkr_fees import (
    IBKROptionFeeConfig, IBKROptionFeeQuery, SOURCE_VERSION,
    catalog, config_hash, default_draft, estimate, replay,
)


def config(**changes):
    return IBKROptionFeeConfig(**dict(dict(plan='PRO', monthly_contracts=0,
        routing='DIRECT', direct_venue='BOX', customer_class='PUBLIC_CUSTOMER',
        tax_rate='0', introducer_per_contract='0', introducer_per_order='0'), **changes))


def query(golden, **changes):
    legs = golden['plan']['spec']['legs'][:1]
    return IBKROptionFeeQuery(**dict(dict(legs=legs,
        premiums=[dict(leg_id=legs[0]['leg_id'], premium='2')], groups=1, attempts=1,
        action='OPEN', trade_date='2026-11-14', penny=True,
        order_kind='SIMPLE', auction='NONE', liquidity='REMOVE',
        counterparty_class='PUBLIC_CUSTOMER', underlying_kind='ETF'), **changes))


def component(result, name):
    return [x for x in result.components if x.name == name]


def amount(result, name):
    return sum(Decimal(x.cash) for x in component(result, name))


def test_editable_draft_preserves_unknown_account_facts():
    draft = default_draft()
    assert draft['source_version'] == SOURCE_VERSION
    assert draft['plan'] == 'UNKNOWN'
    assert draft['monthly_contracts'] is None and draft['customer_class'] == 'UNKNOWN'
    assert draft['tax_rate'] is None and draft['introducer_per_order'] is None
    assert draft['basis'] == 'ESTIMATE'
    assert IBKROptionFeeConfig.model_validate(draft)


def test_current_catalog_contains_twenty_real_on_exchange_orf_rates_and_is_isolated():
    values = catalog()
    assert len(values['orf_per_contract']) == 20
    assert values['orf_per_contract']['BX'] == '0.024'
    assert values['orf_per_contract']['IEX'] == '0'
    assert values['occ_per_contract'] == '0.025' and values['cat_per_contract'] == '0.0003'
    assert values['sec_sell_notional_rate'] == '0.0000206'
    assert values['taf_holiday']['through_date'] == '2026-12-31'
    values['orf_per_contract']['BOX'] = '99'
    assert catalog()['orf_per_contract']['BOX'] == '0.022'


def test_box_buy_components_replay_and_do_not_grant_authority(golden):
    result = estimate(config(), query(golden))
    assert result.complete and result.estimated_total_cash == '1.05'
    assert result.known_subtotal_cash == '1.0473'
    assert amount(result, 'COMMISSION') == Decimal('1')
    assert amount(result, 'ORF') == Decimal('0.022')
    assert amount(result, 'OCC') == Decimal('0.025')
    assert amount(result, 'CAT') == Decimal('0.0003')
    assert amount(result, 'SEC') == amount(result, 'TAF') == 0
    assert replay(result) == result
    assert result.execution_authority is result.guaranteed_upper_bound is False
    assert result.config_hash == config_hash(config())


def test_close_sells_use_independently_specified_close_premium(golden):
    closing = query(golden, action='CLOSE', premiums=[dict(leg_id=golden['plan']['spec']['legs'][0]['leg_id'], premium='3')])
    result = estimate(config(), closing)
    assert amount(result, 'SEC') == Decimal('0.0000206') * 3 * 100
    assert result.known_subtotal_cash == '1.05348'
    assert result.estimated_total_cash == '1.06'


@pytest.mark.parametrize('premium,expected', [('0.049','2.5'),('0.05','5'),('0.099','5'),('0.10','6.5')])
def test_smart_pro_premium_boundaries(golden, premium, expected):
    c = config(routing='SMART', direct_venue=None)
    q = query(golden, groups=10, venue='BOX', premiums=[dict(leg_id=golden['plan']['spec']['legs'][0]['leg_id'], premium=premium)])
    assert amount(estimate(c, q), 'COMMISSION') == Decimal(expected)


@pytest.mark.parametrize('before,groups,expected', [(9999,3,'1.65'),(49999,6,'1.75'),(99999,10,'1.6')])
def test_monthly_commission_tiers_are_marginal(golden, before, groups, expected):
    c = config(routing='SMART', direct_venue=None, monthly_contracts=before)
    assert amount(estimate(c, query(golden, groups=groups, venue='BOX')), 'COMMISSION') == Decimal(expected)


def test_lite_first_thousand_and_unknown_lite_surcharges(golden):
    c = config(plan='LITE', routing='SMART', direct_venue=None, monthly_contracts=999)
    q = query(golden, groups=10, venue='BOX', premiums=[dict(leg_id=golden['plan']['spec']['legs'][0]['leg_id'], premium='0.01')])
    result = estimate(c, q)
    assert amount(result, 'COMMISSION') == Decimal('2.90')
    assert result.estimated_total_cash is None
    assert 'LITE_SURCHARGE_SCHEDULE_NOT_RESOLVED' in result.reason_codes


def test_each_combo_leg_and_modified_attempt_keeps_own_minimum(golden):
    legs = golden['plan']['spec']['legs']
    q = query(golden, legs=legs, premiums=[dict(leg_id=x['leg_id'], premium='0.01') for x in legs],
        order_kind='COMPLEX', attempts=3)
    result = estimate(config(), q)
    assert amount(result, 'COMMISSION') == 6
    assert len(component(result, 'COMMISSION')) == 2
    assert amount(result, 'OCC') == Decimal('0.15')


def test_unknown_smart_venue_and_account_values_do_not_become_zero(golden):
    result = estimate(IBKROptionFeeConfig(), query(golden))
    assert not result.complete and result.estimated_total_cash is None
    for name in ['COMMISSION','ORF','EXCHANGE','INTRODUCER','TAX']:
        assert all(x.cash is None for x in component(result, name))
    assert amount(result, 'OCC') == Decimal('0.025')
    assert result.known_subtotal_cash == '0.0253'


def test_taf_holiday_expiry_is_unknown_for_sells(golden):
    result = estimate(config(), query(golden, action='CLOSE', trade_date='2027-01-01'))
    assert not result.complete and component(result, 'TAF')[0].cash is None
    assert 'TAF_RATE_OUTSIDE_VERIFIED_HOLIDAY' in result.reason_codes


def test_tax_and_introducer_are_explicit_profile_assumptions(golden):
    result = estimate(config(tax_rate='0.09', introducer_per_contract='0.10', introducer_per_order='0.25'), query(golden))
    assert amount(result, 'INTRODUCER') == Decimal('0.35')
    assert amount(result, 'TAX') == Decimal('1.3973') * Decimal('0.09')
    assert result.estimated_total_cash == '1.53'


def test_tampering_requires_full_replay_not_only_self_hash(golden):
    value = estimate(config(), query(golden)).model_dump(mode='json')
    value['components'][0]['cash'] = '0'
    value['evidence_hash'] = digest({k:v for k,v in value.items() if k != 'evidence_hash'})
    with pytest.raises(OptionDomainError, match='does not replay'):
        replay(value)


@pytest.mark.parametrize('changes', [dict(tax_rate='1.01'), dict(tax_rate='-1'),
    dict(introducer_per_contract='-0.01'), dict(routing='SMART', direct_venue='BOX')])
def test_invalid_fee_config_is_rejected(changes):
    with pytest.raises((ValidationError, OptionDomainError)):
        config(**changes)


def test_route_identity_and_stale_source_are_not_silently_replaced(golden):
    with pytest.raises(OptionDomainError, match='differs'):
        estimate(config(), query(golden, venue='BX'))
    with pytest.raises(OptionDomainError, match='snapshot'):
        estimate(config(source_version='old'), query(golden))


@pytest.mark.parametrize('venue,remove,add', [
    ('AMEX','0','0'),('BATS','0.48','-0.25'),('BOX','0.10','0'),('C2','0.40','-0.42'),
    ('CBOE','0.0025','0.0025'),('EDGX','-0.01','-0.01'),('GEMINI','0.44','-0.35'),
    ('IEX','0.34','-0.32'),('ISE','0.39','0'),('MERCURY','-0.02','0'),
    ('MEMX','0.46','-0.49'),('MX2','-0.21','-0.28'),('MIAX','0','0'),
    ('PEARL','0.48','-0.25'),('EMERALD','0.50','-0.45'),('NASDAQOM','0.49','-0.20'),
    ('BX','0.33','-0.30'),('ARCA','0.49','-0.25'),('PHLX','0','0'),('SAPPHIRE','-0.19','-0.30'),
])
def test_twenty_official_qqq_simple_condition_examples_are_independently_expected(venue, remove, add):
    # Every number is the public/penny/QQQ/continuous-session/contra-Pro table
    # example, never a default claim about the user's account or future fill.
    row = next(x for x in catalog()['exchange_condition_examples'] if x['venue']==venue)
    assert Decimal(row['remove_per_contract']) == Decimal(remove)
    assert Decimal(row['add_per_contract']) == Decimal(add)
    assert row['basis']=='EXPLICIT_CONDITION_EXAMPLE_NOT_ACCOUNT_FACT'


def test_smart_orf_range_is_not_an_all_in_bound(golden):
    result=estimate(config(routing='SMART',direct_venue=None),query(golden))
    orf=component(result,'ORF')[0]
    assert orf.cash is None and orf.minimum_cash=='0' and orf.maximum_cash=='0.024'
    assert result.estimated_total_cash is None and result.guaranteed_upper_bound is False
    assert catalog()['smart_estimate']['all_in_total'] is None


def test_unknown_liquidity_does_not_block_a_liquidity_independent_official_rate(golden):
    result=estimate(config(direct_venue='AMEX'),query(golden,liquidity='UNKNOWN'))
    assert amount(result,'EXCHANGE')==0
    assert result.complete


def test_arcas_routed_surcharge_and_digital_etf_rebate_are_not_dropped(golden):
    from types import SimpleNamespace as N
    from ati_shared_sdk.common.options.ibkr_exchange_fees import exchange_rate
    c=N(plan='PRO',routing='DIRECT',direct_venue='ARCA',customer_class='PUBLIC_CUSTOMER')
    q=N(venue=None,order_kind='SIMPLE',auction='NONE',penny=True,liquidity='REMOVE',counterparty_class='PROFESSIONAL_CUSTOMER',venue_routed=None,underlying_kind='ETF')
    assert exchange_rate(c,q,'QQQ',1)[0] is None
    q.venue_routed=True
    assert exchange_rate(c,q,'QQQ',1)[0]==Decimal('1.10')
    q.venue_routed=False
    assert exchange_rate(c,q,'ETH',1)[0]==Decimal('0.44')
    q.order_kind='COMPLEX'
    assert exchange_rate(c,q,'QQQ',1)[0] is None


def test_multiple_attempts_repeat_the_initial_marginal_tier_without_future_discount(golden):
    c=config(routing='SMART',direct_venue=None,monthly_contracts=9999)
    q=query(golden,groups=3,attempts=2,venue='BOX')
    result=estimate(c,q)
    assert amount(result,'COMMISSION')==Decimal('3.30') # initial1.65 repeated, not future1.50
    assert 'ATTEMPTS_REPEAT_INITIAL_VOLUME_TIER_NO_FUTURE_DISCOUNT' in result.reason_codes


def test_existing_contract_quantity_limit_is_not_replaced_by_a_new_fee_limit(golden):
    q=query(golden,groups=1001)
    assert q.groups==1001
    assert amount(estimate(config(),q),'COMMISSION')==1001


def test_nonstandard_and_index_contract_scope_is_enforced_not_only_documented(golden):
    from ati_shared_sdk.common.options.ibkr_fees import validate_fee_contract_scope
    from ati_shared_sdk.common.options.contract import content_hash
    legs=deepcopy(golden['plan']['spec']['legs'][:1])
    for field,value in [('currency','EUR'),('multiplier',1),('exercise_style','EUROPEAN'),('settlement','CASH'),('deliverable_id','NONSTANDARD'),('underlying','SPX')]:
        changed=deepcopy(legs);changed[0]['contract'][field]=value
        with pytest.raises(OptionDomainError,match='IBKR_FEE_CONTRACT_SCOPE_UNSUPPORTED'):
            validate_fee_contract_scope(changed)
    # A syntactically consistent fake physical SPX key still cannot make the
    # stock/ETF formula ignore the actual index-specific fee schedule.
    legs[0]['contract']['underlying']='SPX'
    legs[0]['contract']['contract_id']='opt_'+content_hash('CanonicalContract',legs[0]['contract'])
    with pytest.raises((OptionDomainError,ValueError),match='IBKR_FEE_CONTRACT_SCOPE_UNSUPPORTED'):
        query(golden,legs=legs,premiums=[dict(leg_id=legs[0]['leg_id'],premium='2')])


@pytest.mark.parametrize('routing,venue',[('SMART',None),('DIRECT','BOX')])
def test_unknown_plan_is_not_pro_even_with_complete_volume_and_route(golden,routing,venue):
    c=config(plan='UNKNOWN',monthly_contracts=0,routing=routing,direct_venue=venue)
    result=estimate(c,query(golden,venue='BOX' if routing=='SMART' else None))
    assert not result.complete and result.estimated_total_cash is None
    for name in ['COMMISSION','EXCHANGE']:
        assert all(x.cash is None and 'PRICING_PLAN_UNKNOWN' in x.reason_codes for x in component(result,name))
    assert amount(result,'OCC')==Decimal('0.025')
    assert amount(result,'CAT')==Decimal('0.0003')
    assert amount(result,'ORF')==Decimal('0.022')
    assert result.config.plan=='UNKNOWN' and result.config.source_version==SOURCE_VERSION


def test_default_schema_and_catalog_do_not_infer_an_actual_plan():
    assert IBKROptionFeeConfig().plan=='UNKNOWN'
    assert IBKROptionFeeConfig.model_json_schema()['properties']['plan']['default']=='UNKNOWN'
    assert catalog()['options']['plan']==['UNKNOWN','PRO','LITE']
    for value in ['PRO','LITE']:
        old=config(plan=value)
        assert IBKROptionFeeConfig.model_validate(old.model_dump(mode='json')).plan==value


def test_real_published_pro_lite_json_replays_without_rehashing_it():
    from pathlib import Path
    import json
    fixture=json.loads((Path(__file__).parent/'fixtures/ibkr-fee-estimates-e5f8075.json').read_text())
    assert fixture['source_release']=='e5f8075ae093d025e87b71457bb0f0b081499f7b'
    assert catalog()['pricing_hash']=='ae9bcf8d0b95c22ed14e3594353c5ada813f82c927a9a1360c356b2b9fc6e71e'
    assert catalog()['content_hash']!=catalog()['pricing_hash']
    assert {r['config']['plan'] for r in fixture['estimates']}=={'PRO','LITE'}
    for original in fixture['estimates']:
        result=replay(original)
        assert result.model_dump(mode='json')==original
        assert result.catalog_hash==catalog()['pricing_hash']


def test_financial_rate_changes_change_pricing_hash(monkeypatch):
    from ati_shared_sdk.common.options import ibkr_fees
    before=catalog()
    monkeypatch.setitem(ibkr_fees.ORF,'BOX','0.023')
    changed=catalog()
    assert before['pricing_hash']!=changed['pricing_hash']
    assert before['content_hash']!=changed['content_hash']


def test_financial_source_changes_change_pricing_hash(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace as N
    import json
    from ati_shared_sdk.common.options import ibkr_fees
    before=catalog()
    path=Path(ibkr_fees.__file__).with_name('ibkr_fee_sources.json')
    source=json.loads(path.read_text())
    source['primary_sources'][0]['retained_text_sha256']='a'*64
    monkeypatch.setattr(ibkr_fees,'files',lambda package:N(joinpath=lambda name:N(read_text=lambda:json.dumps(source))))
    changed=catalog()
    assert before['pricing_hash']!=changed['pricing_hash']
    assert before['content_hash']!=changed['content_hash']
