from decimal import Decimal as D

import pytest

from ati_shared_sdk.common.options.model_pricing import ModelResearchInputs, calculate_research_proposals
from ati_shared_sdk.common.options.stress_pricing import StressScenarioCap
from test_model_pricing import original_legs, inputs_for


def terms(**changes):
    return dict(spot_min='598',spot_max='608',spot_step='5',target_times=['2026-10-06T14:00:00Z'],
        iv_shifts=['-0.02','0.02'],maximum_loss_cash='20',round_trip_fee_bound_cash='8',liquidity_haircut_cash='4',**changes)


def test_t06_includes_off_grid_strikes_all_dimensions_and_exact_total_cash_cap():
    legs=original_legs();raw=inputs_for(legs).model_dump(mode='json')
    raw.update(threshold=None,profit_cap=None,stress_cap=terms())
    inputs=ModelResearchInputs.model_validate(raw)
    result=calculate_research_proposals(legs,inputs,valuation_at='2026-10-05T14:00:00Z',
        target_at='2026-10-08T14:00:00Z',groups=2,net_tick='0.01',maximum_signed_debit='3',
        adverse_buffer='0.03',spreads={leg.contract.contract_id:'0.1' for leg in legs},
        max_age_ms=3000,max_leg_skew_ms=1000,total_fee_bound_cash='8')
    variant=next(v for v in result['variants'] if v['variant_id']=='T06')
    assert variant['calculation_available'],variant['reason_codes']
    assert not variant['available'] and variant['research_only'] and not result['execution_authority']
    rows=variant['scenarios'];calculation=variant['calculation']
    assert {r['underlying_price'] for r in rows}=={'598','600','603','605','608'}
    assert len(rows)==10 and all(len(r['legs'])==2 for r in rows)
    minimum=min(D(r['liquidation_cash']) for r in rows)
    limit=D(variant['entry_signed_limit'])
    assert limit% D('0.01')==0 and limit<=D('3')
    assert D(calculation['sampled_loss_cash'])==2*100*limit+D('8')-minimum<=D('20')
    assert calculation['interior_strikes_included'] and not calculation['global_worst_case_proven']


@pytest.mark.parametrize('change',[
    {'spot_step':'3'}, {'spot_min':'NaN'}, {'iv_shifts':['0.01','0.02']},
    {'maximum_loss_cash':'-1'}, {'target_times':['not-a-date']}, {'cash_basis':'PER_LEG'},
])
def test_invalid_or_ambiguous_domains_are_rejected(change):
    raw=terms();raw.update(change)
    with pytest.raises(ValueError):StressScenarioCap.model_validate(raw)


def test_absent_stress_terms_preserve_legacy_model_input_wire():
    raw=inputs_for(original_legs()).model_dump(mode='json')
    assert 'stress_cap' not in raw
